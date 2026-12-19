"""Offline real-Hermes harness for HostYourAI behavioral scenarios.

This module owns host validation, process isolation, plugin discovery and the scripted
model boundary. The suite owns the scenario actions, expected cases and assertions.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

MODEL = "hyai/auto"
PROVIDER = "hostyourai"
BASE_URL = "https://hostyourai.com/api/v1"
SYSTEM_PATH = "/usr/bin:/bin"
FORMATS = ("body", "headers")
FINAL_REPLY = "Invented final reply."
# Only known routing values can cross the child boundary, even on a failing request.
WIRE_VALUES = frozenset(
    "auto chat code reason summarise classify extract rag legal balanced speed cost quality".split()
)


class HarnessError(RuntimeError):
    """An infrastructure failure (not evidence of a behavioral regression)."""


def require(condition, message):
    if not condition:
        raise HarnessError(message)


def _host_module(source, name, relative_path=None):
    """Before loading a host module, check its exact path, then check the loaded module."""
    expected = source / (relative_path or name.replace(".", "/") + ".py")
    spec = importlib.util.find_spec(name)
    require(spec and spec.origin and Path(spec.origin).resolve() == expected, f"wrong host origin: {name}")
    module = importlib.import_module(name)
    require(
        Path(getattr(module, "__file__", "") or "").resolve() == expected, f"wrong loaded host origin: {name}"
    )
    return module


def _check_checkout(source, revision):
    require(sys.flags.isolated and sys.dont_write_bytecode, "run with python -I -B")
    require(re.fullmatch(r"[0-9a-f]{40}", revision), "expected a full lowercase Hermes commit SHA")
    require(shutil.which("bwrap", path=SYSTEM_PATH), "Bubblewrap is required; no unsandboxed fallback")

    def git(*args):
        process = subprocess.run(
            ["git", "-C", source, *args],
            env={
                "PATH": SYSTEM_PATH,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_OPTIONAL_LOCKS": "0",
            },
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        require(process.returncode == 0, "could not verify Hermes checkout")
        return process.stdout.strip()

    require(
        Path(git("rev-parse", "--show-toplevel")).resolve() == source, "expected the Hermes checkout root"
    )
    require(git("rev-parse", "HEAD") == revision, "Hermes HEAD does not match the required SHA")
    require(not git("status", "--porcelain=v1", "--untracked-files=all"), "Hermes checkout is dirty")


def _net_namespace():
    return Path("/proc/self/ns/net").stat().st_ino


def _guard_network():
    attempts = []

    def audit(event, _args):
        if event in {
            "socket.connect",
            "socket.getaddrinfo",
            "socket.gethostbyaddr",
            "socket.gethostbyname",
            "socket.getnameinfo",
            "socket.sendmsg",
            "socket.sendto",
        }:
            # Record before raising: Hermes and the plugin can swallow socket exceptions.
            # Never retain a target. Creation and bind alone do not transmit anything;
            # urllib3 probes IPv6 by binding an ephemeral loopback socket at import.
            attempts.append(event)
            raise HarnessError(f"network audit blocked {event}")

    sys.addaudithook(audit)
    return attempts


def tool_reply(index, action=None):
    """One unknown-tool round, with an optional edit before the model reply is returned."""
    call = SimpleNamespace(
        id=f"call_invented_{index}",
        type="function",
        function=SimpleNamespace(name="invented_missing_tool", arguments="{}"),
    )
    return (SimpleNamespace(content="", tool_calls=[call]), "tool_calls", action)


def finish_reply(action=None):
    return (SimpleNamespace(content=FINAL_REPLY, tool_calls=None), "stop", action)


class _RetryableReply(RuntimeError):
    status_code = 500


def retry_reply(action=None):
    return (_RetryableReply("invented upstream failure"), None, action)


def _hints(values, keys):
    """Preserve known hints and channel presence, without retaining arbitrary keys/values."""
    if not isinstance(values, dict):
        return {"unexpected": True}
    result = {}
    for name, value in values.items():
        if name in keys:
            result[name] = value if isinstance(value, str) and value in WIRE_VALUES else "<unexpected>"
        else:
            result["unexpected"] = True
    return result


class AgentLoop:
    """One child's real host environment; can run multiple turns or agents on that profile."""

    def __init__(self, source, dispatch, home):
        self.home = home
        _host_module(source, "hermes_cli", "hermes_cli/__init__.py")
        constants = _host_module(source, "hermes_constants")
        _host_module(source, "hermes_cli.config")
        _host_module(source, "hermes_cli.plugins_state")
        plugins = _host_module(source, "hermes_cli.plugins")
        _host_module(source, "hermes_cli.middleware")
        providers = _host_module(source, "providers", "providers/__init__.py")
        dispatch_module = "hermes_cli.plugin_command_dispatch"
        if dispatch == "dispatch":
            self.dispatcher = _host_module(source, dispatch_module).invoke_plugin_command
            _host_module(source, "hermes_cli.plugins_context")
        else:
            require(importlib.util.find_spec(dispatch_module) is None, "legacy selected on a dispatch host")
            self.dispatcher = None

        require(constants.get_hermes_home() == home, "Hermes did not select the synthetic home")
        plugins.discover_plugins()
        self.handler = plugins.get_plugin_command_handler("hyai")
        profile = providers.get_provider_profile(PROVIDER)
        require(callable(self.handler) and profile is not None, "provider or command was not registered")
        plugin = inspect.getmodule(type(profile))
        plugin_file = home / "plugins" / PROVIDER / "__init__.py"
        origin = getattr(plugin, "__file__", "") or ""
        require(
            Path(origin).resolve() == plugin_file,
            "provider must originate from the synthetic plugin copy",
        )
        self.plugin = plugin
        self.ctx = getattr(plugin, "_ctx", None)
        require(isinstance(self.ctx, plugins.PluginContext), "plugin did not receive a real PluginContext")
        self.agent_class = _host_module(source, "run_agent").AIAgent
        _host_module(source, "agent.process_bootstrap")
        _host_module(source, "agent.turn_api_request")
        tools = "tools.schemas" if (source / "tools/schemas.py").is_file() else "model_tools"
        self.tools = _host_module(source, tools)
        self.requests = []
        self.replies = []
        self.sessions = {}

    def command(self, args):
        if self.dispatcher is None:
            reply = self.handler(args)
        else:
            reply = self.dispatcher(self.handler, args, source="cli")
        require(isinstance(reply, str) and reply, "registered command returned no text")
        return reply

    def edit(self, args):
        self.replies.append({"cleared": "cleared" in self.command(args)})

    def make_agent(self, provider=PROVIDER, model=MODEL, base_url=BASE_URL):
        with (
            patch.object(self.tools, "get_tool_definitions", return_value=[]),
            patch.object(self.tools, "check_toolset_requirements", return_value={}),
            patch("agent.process_bootstrap.OpenAI"),
        ):
            agent = self.agent_class(
                api_key="invented",  # Not a usable credential.
                base_url=base_url,
                provider=provider,
                model=model,
                quiet_mode=True,
                skip_context_files=True,  # scan: allow (Hermes kwarg)
                skip_memory=True,
            )
        require(agent.model == model and agent.provider == provider, "unexpected initialized model/provider")
        agent.client = MagicMock()
        agent._cached_system_prompt = "You are helpful."
        agent._use_prompt_caching = False
        agent.tool_delay = 0
        agent.compression_enabled = False
        agent.save_trajectories = False
        agent.stream = False
        return agent

    def run(self, agent, prompt, steps, label="main"):
        """Run a real turn to completion, consuming exactly the declared model steps."""
        steps = list(steps)
        require(steps and steps[-1][1] == "stop", "a scripted turn must end with finish_reply()")
        expected_model = agent.model
        cursor = 0
        fault = None

        def create(**kwargs):
            nonlocal cursor, fault
            try:
                require(cursor < len(steps), "unexpected fake model call (script exhausted)")
                require(kwargs.get("model") == expected_model, "unexpected request model at fake client")
                require(bool(agent.session_id), "missing session ID on outgoing request")
                session = self.sessions.setdefault(agent.session_id, len(self.sessions) + 1)
                body = (kwargs.get("extra_body") or {}).get("hyai", {})
                headers = {
                    k: v
                    for k, v in (kwargs.get("extra_headers") or {}).items()
                    if k.upper().startswith("X-HYAI")
                }
                self.requests.append(
                    {
                        "agent": label,
                        "session": session,
                        "body": _hints(body, {"task", "policy"}),
                        "headers": _hints(headers, {"X-HYAI-Task", "X-HYAI-Policy"}),
                    }
                )
                reply, finish, action = steps[cursor]
                cursor += 1
                if callable(action):
                    action(agent)
                elif action is not None:
                    self.edit(action)
            except BaseException as exc:
                # Script/action faults are sticky even if the host retries and eventually succeeds.
                fault = exc if isinstance(exc, HarnessError) else HarnessError("fake model callback failed")
                raise
            if isinstance(reply, Exception):
                raise reply  # Intended retry, not a fixture fault.
            return SimpleNamespace(
                choices=[SimpleNamespace(message=reply, finish_reason=finish)],
                model=expected_model,
                usage=None,
            )

        agent.client.chat.completions.create.side_effect = create
        try:
            result = agent.run_conversation(prompt)
        finally:
            if fault is not None:
                raise fault from None
        require(cursor == len(steps), f"unused fake model replies: {len(steps) - cursor}")
        require(
            result.get("completed") is True
            and result.get("final_response") == FINAL_REPLY
            and not result.get("failed"),
            "real turn did not complete with the scripted final reply",
        )


def run_child(source, dispatch, transport, parent_net, scenario, action):
    """Validate the private child environment, execute an action, and emit a bounded protocol."""
    home = Path.cwd()
    stage = "sandbox setup"
    attempts = []
    try:
        require(
            _net_namespace() != int(parent_net) and {name for _, name in socket.if_nameindex()} == {"lo"},
            "expected a private network namespace with only loopback",
        )
        require(
            all(Path(os.environ.get(k, "/")) == home for k in ("HOME", "HERMES_HOME", "TMPDIR")),
            "wrong synthetic home",
        )
        attempts = _guard_network()
        stage = "host setup"
        loop = AgentLoop(source, dispatch, home)
        stage = "scenario"
        extra = action(loop)
        require(bool(loop.requests), "scenario made no fake model calls")
        response = {
            "observed": {"requests": loop.requests, "replies": loop.replies, "transport": transport, **extra},
        }
    except HarnessError as exc:
        response = {"error": f"{stage}: {exc}"}
    except BaseException:
        # Host/SDK exceptions can contain private data. Do not forward exception text or tracebacks.
        response = {"error": f"{stage}: unexpected exception"}
    if attempts:
        response = {"error": f"network audit: {', '.join(sorted(set(attempts)))}"}
    (home / "probe-result.json").write_text(
        json.dumps({"case": [scenario, transport], **response}), encoding="utf-8"
    )
    return int("error" in response)


class ProbeRunner:
    """Launch a fresh, network-isolated child for each scenario/format."""

    def __init__(self, source, revision, dispatch, entry):
        start = time.perf_counter()
        self.source = source.resolve(strict=True)
        _check_checkout(self.source, revision)
        self.dispatch = dispatch
        self.bwrap = shutil.which("bwrap", path=SYSTEM_PATH) or "bwrap"
        self.entry = entry.resolve(strict=True)
        self.plugin = self.entry.parents[1] / PROVIDER
        self.timings = {}
        self.parent_net = _net_namespace()
        self.validation_seconds = time.perf_counter() - start

    def probe(self, scenario, transport):
        case_id = (scenario, transport)
        require(case_id not in self.timings and transport in FORMATS, "duplicate or invalid probe")
        start = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="hyai-loop-") as scratch:
            home = Path(scratch).resolve()
            (home / "empty-bundled").mkdir()
            shutil.copytree(
                self.plugin, home / "plugins" / PROVIDER, ignore=shutil.ignore_patterns("__pycache__")
            )
            routing = {"transport": "headers"} if transport == "headers" else {}
            config = {
                "model": {"default": MODEL, "provider": PROVIDER},
                "plugins": {
                    "enabled": [PROVIDER],
                    "entries": {PROVIDER: {"settings": {"hyai_routing": routing}}},
                },
            }
            (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
            env = {
                "HOME": str(home),
                "HERMES_HOME": str(home),
                "TMPDIR": str(home),
                "HERMES_BUNDLED_PLUGINS": str(home / "empty-bundled"),
                "PATH": f"{Path(sys.executable).parent}:{SYSTEM_PATH}",
            }
            argv = [
                self.bwrap,
                "--unshare-net",
                "--unshare-pid",
                "--die-with-parent",
                "--ro-bind",
                "/",
                "/",
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--bind",
                str(home),
                str(home),
                "--chdir",
                str(home),
                "--clearenv",
            ]
            for name, value in env.items():
                argv.extend(("--setenv", name, value))
            child_start = time.perf_counter()
            try:
                child = subprocess.run(
                    [
                        *argv,
                        "--",
                        sys.executable,
                        "-I",
                        "-B",
                        "-X",
                        f"pycache_prefix={home / 'pycache'}",
                        str(self.entry),
                        "--probe",
                        scenario,
                        str(self.source),
                        transport,
                        self.dispatch,
                        str(self.parent_net),
                    ],
                    env={"PATH": SYSTEM_PATH},
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=120,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise HarnessError("sandboxed probe exceeded 120 s") from None
            child_seconds = time.perf_counter() - child_start
            try:
                response = json.loads((home / "probe-result.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise HarnessError(
                    f"probe result missing or invalid (child exit {child.returncode})"
                ) from None
            require(
                isinstance(response, dict) and response.get("case") == list(case_id),
                "probe result identity mismatch",
            )
            if child.returncode == 1 and set(response) == {"case", "error"}:
                raise HarnessError(response["error"])
            require(
                child.returncode == 0 and set(response) == {"case", "observed"},
                "invalid probe exit or result",
            )
            observed = response["observed"]
            require(
                isinstance(observed, dict)
                and observed.get("transport") == transport
                and bool(observed.get("requests")),
                "missing request observations or incorrect format",
            )
        self.timings[case_id] = (child_seconds, time.perf_counter() - start)
        return observed


def run_suite(test_class, required, probe_runner):
    """Require exactly one successful launch and one assertion outcome per declared identity."""
    start = time.perf_counter()
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_class)
    expected = Counter(
        (method, scenario, fmt) for method, cases in required.items() for scenario in cases for fmt in FORMATS
    )
    require(expected and set(expected.values()) == {1}, "empty or duplicate required case inventory")
    require(
        len({(s, f) for _, s, f in expected}) == len(expected), "scenario IDs must be unique across methods"
    )
    methods = Counter(test.id().rsplit(".", 1)[-1] for test in suite)
    require(methods == Counter(required.keys()), "discovered methods do not match required inventory")
    test_class.probes = probe_runner
    observed = Counter()

    class Result(unittest.TextTestResult):
        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            case = subtest.params.get("case")
            if case is not None:
                method = test.id().rsplit(".", 1)[-1]
                scenario, fmt = case
                observed[method, scenario, fmt] += 1
                timings = probe_runner.timings.get(case)
                timing_text = (
                    f"child={timings[0]:.3f}s total={timings[1]:.3f}s" if timings else "no valid probe"
                )
                verdict = (
                    "pass"
                    if err is None
                    else "failure"
                    if issubclass(err[0], test.failureException)
                    else "error"
                )
                print(f"case {scenario} [{fmt}] {verdict} {timing_text}", flush=True)

    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    elapsed = time.perf_counter() - start
    child_total = sum(child for child, _ in probe_runner.timings.values())
    print(
        f"methods={result.testsRun} probes={len(probe_runner.timings)}/{len(expected)} "
        f"failures={len(result.failures)} errors={len(result.errors)} skips={len(result.skipped)} "
        f"expected_failures={len(result.expectedFailures)} unexpected_successes={len(result.unexpectedSuccesses)} "
        f"validation={probe_runner.validation_seconds:.3f}s suite={elapsed:.3f}s children={child_total:.3f}s",
        flush=True,
    )
    require(observed == expected, "executed subtests do not match required scenario/format inventory")
    require(
        probe_runner.timings.keys() == {(s, f) for _, s, f in expected},
        "missing or unexpected completed probes",
    )
    return int(not result.wasSuccessful() or bool(result.skipped or result.expectedFailures))


def suite_parser(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--dispatch", choices=("legacy", "dispatch"), required=True)
    return parser
