"""Offline R6 regression against a pinned Hermes Agent checkout (see README.md here).

Each scenario copies this checkout's plugin into a fresh temporary Hermes home.
A second Python process reloads that same home to test persistence across restart.
"""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODEL = "hyai/auto"
PROMPT = "Explain why sorting a short list of invented numbers is useful."
EXTRA_OPTIONS = {"fixture_option": {"nested": "preserve"}}
REQUIRED_TESTS = {
    "test_real_plugin_context_merges_omitted_nested_keys",
    "test_clear_manual_task_and_policy",
    "test_off_stops_classification_on_the_next_message",
    "test_wrong_host_source_is_rejected",
}


def _host_module(source, name, relative_path):
    expected = source / relative_path

    def check_origin(origin):
        if origin is None or Path(origin).resolve() != expected:
            raise AssertionError(f"Wrong Hermes import origin for {name}: {origin!r}; expected {expected}")

    # Reject an unexpected package before executing it, then check what actually loaded.
    spec = importlib.util.find_spec(name)
    check_origin(spec.origin if spec else None)
    module = importlib.import_module(name)
    check_origin(getattr(module, "__file__", None))
    return module


def _probe(operation, source, dispatch):
    """Child only: real discovery, PluginContext, command and middleware; no model I/O."""
    attempts = []

    def no_network(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"} or (
            event == "socket.__new__" and args[1] in (socket.AF_INET, socket.AF_INET6)
        ):
            attempts.append(event)
            raise AssertionError(f"Unexpected network activity: {event}")

    sys.addaudithook(no_network)
    _host_module(source, "hermes_cli", "hermes_cli/__init__.py")
    constants = _host_module(source, "hermes_constants", "hermes_constants.py")
    _host_module(source, "hermes_cli.config", "hermes_cli/config.py")
    _host_module(source, "hermes_cli.plugins_state", "hermes_cli/plugins_state.py")
    plugins = _host_module(source, "hermes_cli.plugins", "hermes_cli/plugins.py")
    middleware = _host_module(source, "hermes_cli.middleware", "hermes_cli/middleware.py")
    providers = _host_module(source, "providers", "providers/__init__.py")
    dispatch_module = "hermes_cli.plugin_command_dispatch"
    if dispatch == "dispatch":
        dispatcher = _host_module(source, dispatch_module, "hermes_cli/plugin_command_dispatch.py")
        _host_module(source, "hermes_cli.plugins_context", "hermes_cli/plugins_context.py")
    elif importlib.util.find_spec(dispatch_module) is not None:
        raise AssertionError("Expected a legacy host without plugin_command_dispatch")

    home = Path.cwd()
    if constants.get_hermes_home() != home:
        raise AssertionError("Expected the temporary Hermes home")
    plugins.discover_plugins()
    handler = plugins.get_plugin_command_handler("hyai")
    profile = providers.get_provider_profile("hostyourai")
    if handler is None or profile is None:
        raise AssertionError("Plugin discovery did not register the /hyai command and hostyourai provider")
    plugin = inspect.getmodule(type(profile))
    plugin_file = getattr(plugin, "__file__", None)
    if (
        plugin is None
        or not plugin_file
        or Path(plugin_file).resolve() != home / "plugins/hostyourai/__init__.py"
    ):
        raise AssertionError("Provider was not loaded from the temporary plugin copy")
    ctx = plugin._ctx
    if not isinstance(ctx, plugins.PluginContext):
        raise AssertionError("The discovered plugin did not receive a real PluginContext")

    def command(args):
        if dispatch == "dispatch":
            return dispatcher.invoke_plugin_command(handler, args, source="cli")
        return handler(args)

    with patch.object(plugin, "_classify", return_value="legal") as classifier:

        def observe(turn_id):
            prev_calls = classifier.call_count
            prompt = f"{PROMPT} ({turn_id})"
            messages = [{"role": "user", "content": prompt}]
            plugins.invoke_hook(
                "pre_llm_call",
                turn_id=turn_id,
                user_message=prompt,
                conversation_history=messages,
                model=MODEL,
                platform="cli",
            )
            _, extras = profile.build_api_kwargs_extras(model=MODEL)
            request = {"model": MODEL, "messages": messages, **extras}
            if body := profile.build_extra_body(model=MODEL):
                request["extra_body"] = body
            final = middleware.apply_llm_request_middleware(
                request, turn_id=turn_id, model=MODEL, provider="hostyourai"
            )
            state = ctx.get_config(plugin.CONFIG_KEY, {})
            return {
                "status": command("status"),
                "task": state.get("task"),
                "policy": state.get("policy"),
                "transport": state.get("transport"),
                "fixture_option": state.get("fixture_option"),
                "body": final.payload.get("extra_body", {}),
                "headers": final.payload.get("extra_headers", {}),
                "classifier_calls": classifier.call_count - prev_calls,
            }

        if operation == "merge-control":
            # Independent of the slash handler: measure omission vs explicit null on the host's public API.
            key = "r6_merge_probe"
            ctx.set_config(key, {"nested": {"hint": "code", "option": "preserve"}})
            ctx.set_config(key, {"nested": {"option": "preserve"}})
            omitted = ctx.get_config(key)
            ctx.set_config(key, {"nested": {"hint": None}})
            result = {"omitted": omitted, "explicit_null": ctx.get_config(key)}
        elif operation == "restart":
            result = observe("after-restart")
        elif operation in {"clear", "off"}:
            if operation == "clear":
                command("code speed")
            else:
                command("policy speed")
                command("task auto")
            before = observe("before-reset")
            first_reply = command(operation)
            first = observe("after-first-reset")
            repeated_reply = command(operation)
            repeated = observe("after-repeated-reset")
            result = {
                "before": before,
                "first": first,
                "repeated": repeated,
                "replies": [first_reply, repeated_reply],
            }
        else:
            raise ValueError(f"Unknown probe operation: {operation}")

    if attempts:
        raise AssertionError(f"Unexpected network attempts: {attempts}")
    (home / "probe-result.json").write_text(json.dumps(result), encoding="utf-8")


class RoutingResetIntegration(unittest.TestCase):
    source: Path
    dispatch: str

    def fresh_home(self, transport):
        scratch = tempfile.TemporaryDirectory(prefix="hyai-r6-")
        self.addCleanup(scratch.cleanup)
        home = Path(scratch.name).resolve()
        (home / "empty-bundled").mkdir()
        shutil.copytree(
            ROOT / "hostyourai", home / "plugins/hostyourai", ignore=shutil.ignore_patterns("__pycache__")
        )
        config = {
            "plugins": {
                "enabled": ["hostyourai"],
                "entries": {
                    "hostyourai": {
                        "settings": {
                            "hyai_routing": (
                                {**EXTRA_OPTIONS, "transport": transport}
                                if transport is not None
                                else EXTRA_OPTIONS
                            ),
                        }
                    }
                },
            }
        }
        # JSON is a YAML subset. Seed only invented settings, never copy a profile.
        (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
        return home

    def spawn_probe(self, home, operation, source):
        env = {
            "HOME": str(home),
            "HERMES_HOME": str(home),
            "TMPDIR": str(home),
            "HERMES_BUNDLED_PLUGINS": str(home / "empty-bundled"),
        }
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-X",
                f"pycache_prefix={home / 'empty-pycache'}",
                str(Path(__file__).resolve()),
                "--probe",
                operation,
                str(source),
                self.dispatch,
            ],
            cwd=home,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def run_probe(self, home, operation):
        result_path = home / "probe-result.json"
        result_path.unlink(missing_ok=True)
        child = self.spawn_probe(home, operation, self.source)
        self.assertEqual(
            child.returncode, 0, f"Probe setup/execution failed:\n{child.stdout}\n{child.stderr}"
        )
        return json.loads(result_path.read_text(encoding="utf-8"))

    def test_wrong_host_source_is_rejected(self):
        home = self.fresh_home(None)
        child = self.spawn_probe(home, "merge-control", home / "not-the-host")
        self.assertNotEqual(child.returncode, 0)
        self.assertIn("Wrong Hermes import origin for hermes_cli", child.stderr)
        self.assertIn(str(self.source / "hermes_cli/__init__.py"), child.stderr)
        self.assertFalse((home / "probe-result.json").exists())

    def test_real_plugin_context_merges_omitted_nested_keys(self):
        observed = self.run_probe(self.fresh_home("headers"), "merge-control")
        self.assertEqual(
            observed,
            {
                "omitted": {"nested": {"hint": "code", "option": "preserve"}},
                "explicit_null": {"nested": {"hint": None, "option": "preserve"}},
            },
        )

    def assert_reset_round_trip(self, operation, saved_task, emitted_hints, initial_calls):
        for transport in (None, "headers"):
            with self.subTest(wire_format=transport or "body"):
                home = self.fresh_home(transport)
                live = self.run_probe(home, operation)
                restart = self.run_probe(home, "restart")
                before = live["before"]
                self.assertIn(f"task={saved_task}", before["status"])
                if "policy" in emitted_hints:
                    self.assertIn(f"policy={emitted_hints['policy']}", before["status"])
                self.assertEqual(before["classifier_calls"], initial_calls)
                self.assertEqual(before["body"], {"hyai": emitted_hints} if transport is None else {})
                self.assertEqual(
                    before["headers"],
                    {f"X-HYAI-{name.title()}": value for name, value in emitted_hints.items()}
                    if transport == "headers"
                    else {},
                )
                for reply in live["replies"]:
                    self.assertIn("cleared", reply)
                for phase, observed in (
                    ("first", live["first"]),
                    ("repeat", live["repeated"]),
                    ("restart", restart),
                ):
                    with self.subTest(phase=phase):
                        status = observed["status"]
                        self.assertEqual(
                            {name: value for name, value in observed.items() if name != "status"},
                            {
                                "task": None,
                                "policy": None,
                                "transport": transport,
                                **EXTRA_OPTIONS,
                                "body": {},
                                "headers": {},
                                "classifier_calls": 0,
                            },
                            status,
                        )
                        self.assertIn("not set", status)

    def test_clear_manual_task_and_policy(self):
        self.assert_reset_round_trip("clear", "code", {"task": "code", "policy": "speed"}, 0)

    def test_off_stops_classification_on_the_next_message(self):
        self.assert_reset_round_trip("off", "auto", {"task": "legal", "policy": "speed"}, 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--dispatch", choices=("legacy", "dispatch"), required=True)
    args = parser.parse_args()
    source = args.source.resolve(strict=True)

    def git(*args):
        return subprocess.check_output(["git", "-C", source, *args], text=True).strip()

    if not re.fullmatch(r"[0-9a-f]{40}", args.revision) or git("rev-parse", "HEAD") != args.revision:
        parser.error("Hermes checkout HEAD does not match the required full commit SHA")
    if Path(git("rev-parse", "--show-toplevel")).resolve() != source or git("status", "--porcelain"):
        parser.error("Hermes source must be the root of a clean checkout")

    RoutingResetIntegration.source = source
    RoutingResetIntegration.dispatch = args.dispatch
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RoutingResetIntegration)
    methods = {test.id().rsplit(".", 1)[-1] for test in suite if isinstance(test, unittest.TestCase)}
    if missing := REQUIRED_TESTS - methods:
        parser.error(f"Missing required R6 checks: {sorted(missing)}")
    print(f"R6: pinned Hermes {args.revision}, command path={args.dispatch}", flush=True)
    test_count = suite.countTestCases()
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.testsRun != test_count or result.skipped or result.expectedFailures:
        print("R6: every discovered check must run without skips or expected failures", file=sys.stderr)
        return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--probe"]:
        _, _, operation, source, dispatch = sys.argv
        _probe(operation, Path(source), dispatch)
    else:
        sys.exit(main())
