"""Offline routing, classifier-scope and command-picker checks on pinned Hermes.

Each scenario copies this checkout's plugin into a fresh temporary Hermes home.
R6 also reloads the home in a second Python process to test restart persistence.
"""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import re
import runpy
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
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
    "test_A2_same_turn_off_suppresses_cached_task",
    "test_A2_same_turn_clear_suppresses_cached_task",
    "test_A2_same_turn_manual_task_wins",
    "test_A2_same_turn_policy_edit_retains_cached_task",
    "test_A5_single_profile_with_real_secret_api",
    "test_A5_single_profile_when_secret_api_is_absent",
    "test_A5_scoped_key_wins_over_launch_environment",
    "test_A5_overlapping_multiplexed_profiles_stay_isolated",
    "test_A7_missing_scoped_key_never_uses_launch_key",
    "test_A7_unscoped_multiplexed_read_refuses_launch_key",
    "test_A8_timed_out_worker_retains_its_origin_scope",
    "test_wrong_host_source_is_rejected",
    "test_R12_explicit_and_malformed_dispatch_without_prompt",
    "test_R14_no_picker_surface_falls_back_without_writing",
}
DISPATCH_PICKER_TESTS = {
    "test_picker_host_clarify_controls",
    "test_R15_scripted_selection_saves_value_and_preserves_other_settings",
    "test_R14_scripted_cancel_timeout_and_invalid_do_not_write",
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
    picker = operation.startswith("picker:")

    def no_network(event, args):
        # The gateway imports urllib3's unconnected IPv6 capability probe; allow
        # bare sockets there, but still forbid DNS and actual I/O.
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg"} or (
            not picker and event == "socket.__new__" and args[1] in (socket.AF_INET, socket.AF_INET6)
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
    scoped = operation.startswith("scope:")
    if scoped:
        _host_module(source, "agent", "agent/__init__.py")
        scope = _host_module(source, "agent.secret_scope", "agent/secret_scope.py")
        if dispatch == "dispatch":
            _host_module(source, "hermes_scope", "hermes_scope.py")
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

    if picker:
        picker_probe = runpy.run_path(str(Path(__file__).with_name("picker.py")))["probe"]

        def host_module(name, relative_path):
            return _host_module(source, name, relative_path)

        _save_probe(home, picker_probe(operation, dispatch, host_module, ctx, plugin, command), attempts)
        return

    def invoke_hook(turn_id, session_id=None):
        prompt = f"{PROMPT} ({turn_id})"
        messages = [{"role": "user", "content": prompt}]
        plugins.invoke_hook(
            "pre_llm_call",
            turn_id=turn_id,
            session_id=session_id,
            user_message=prompt,
            conversation_history=messages,
            model=MODEL,
            platform="cli",
        )
        return messages

    def build_request(messages, session_id=None):
        context = {"model": MODEL, "session_id": session_id}
        extra_body, extras = profile.build_api_kwargs_extras(**context)
        request = {"model": MODEL, "messages": messages, **extras}
        if body := {**profile.build_extra_body(**context), **extra_body}:
            request["extra_body"] = body
        return request

    def route(request, turn_id, session_id=None):
        return middleware.apply_llm_request_middleware(
            request, turn_id=turn_id, session_id=session_id, model=MODEL, provider="hostyourai"
        ).payload

    def wire(request):
        return {"body": request.get("extra_body", {}), "headers": request.get("extra_headers", {})}

    if scoped:
        scope_probe = runpy.run_path(str(Path(__file__).with_name("classifier_scope.py")))["probe"]
        result = scope_probe(operation.removeprefix("scope:"), scope, ctx, plugin, invoke_hook, route, PROMPT)
        _save_probe(home, result, attempts)
        return

    same_turn = operation.startswith("same-turn:")
    with patch.object(plugin, "_classify", return_value="chat" if same_turn else "legal") as classifier:

        def observe(turn_id):
            prev_calls = classifier.call_count
            final = route(build_request(invoke_hook(turn_id)), turn_id)
            state = ctx.get_config(plugin.CONFIG_KEY, {})
            return {
                "status": command("status"),
                "task": state.get("task"),
                "policy": state.get("policy"),
                "transport": state.get("transport"),
                "fixture_option": state.get("fixture_option"),
                **wire(final),
                "classifier_calls": classifier.call_count - prev_calls,
            }

        if same_turn:
            edit = operation.removeprefix("same-turn:")
            turn_id, session_id, compressed = "invented-turn", "invented-session", "invented-compressed"
            command("policy cost")
            command("task auto")
            messages = invoke_hook(turn_id, session_id)
            before_request = build_request(messages, session_id)
            before_provider = deepcopy(before_request)
            before = route(before_request, turn_id, session_id)
            # Compression changes the session ID, not the turn. No second user hook runs.
            unchanged = route(build_request(messages, compressed), turn_id, compressed)
            reply = command(edit)
            status = command("status")
            after_request = build_request(messages, compressed)
            after_provider = deepcopy(after_request)
            after = route(after_request, turn_id, compressed)
            result = {
                "before_provider": wire(before_provider),
                "before": wire(before),
                "unchanged_across_sessions": wire(unchanged),
                "reply": reply,
                "status": status,
                "after_provider": wire(after_provider),
                "after": wire(after),
                "provider_requests_unchanged": before_request == before_provider
                and after_request == after_provider,
                "classifier_calls": classifier.call_count,
            }
        elif operation == "merge-control":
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

    _save_probe(home, result, attempts)


def _save_probe(home, result, attempts):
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
                "-X",
                "thread_inherit_context=0",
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
        # Do not forward classifier logs or tracebacks: a candidate could disclose input in them.
        detail = (
            "child output withheld" if operation.startswith("scope:") else f"{child.stdout}\n{child.stderr}"
        )
        self.assertEqual(child.returncode, 0, f"Probe {operation} setup/execution failed: {detail}")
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

    def assert_same_turn_edit(self, edit, reply, status, provider_hints, final_hints):
        for transport in (None, "headers"):
            with self.subTest(wire_format=transport or "body"):
                observed = self.run_probe(self.fresh_home(transport), f"same-turn:{edit}")

                def wire(hints, transport=transport):
                    return {
                        "body": {"hyai": hints} if transport is None and hints else {},
                        "headers": {f"X-HYAI-{name.title()}": value for name, value in hints.items()}
                        if transport == "headers"
                        else {},
                    }

                self.assertEqual(observed["before_provider"], wire({"policy": "cost"}))
                cached = wire({"task": "chat", "policy": "cost"})
                self.assertEqual(observed["before"], cached, "initial cached classification")
                self.assertEqual(
                    observed["unchanged_across_sessions"], cached, "cached task after session change"
                )
                self.assertIn(reply, observed["reply"])
                self.assertIn(status, observed["status"])
                self.assertEqual(observed["after_provider"], wire(provider_hints), "provider after edit")
                self.assertTrue(
                    observed["provider_requests_unchanged"], "middleware mutated a provider request"
                )
                self.assertEqual(observed["classifier_calls"], 1, "classification count for the whole turn")
                self.assertEqual(
                    observed["after"], wire(final_hints), f"same-turn middleware after /hyai {edit}"
                )

    def test_A2_same_turn_off_suppresses_cached_task(self):
        self.assert_same_turn_edit("off", "cleared", "not set", {}, {})

    def test_A2_same_turn_clear_suppresses_cached_task(self):
        self.assert_same_turn_edit("clear", "cleared", "not set", {}, {})

    def test_A2_same_turn_manual_task_wins(self):
        manual = {"task": "code", "policy": "cost"}
        self.assert_same_turn_edit("task code", "task=code", "task=code", manual, manual)

    def test_A2_same_turn_policy_edit_retains_cached_task(self):
        self.assert_same_turn_edit(
            "policy quality",
            "policy=quality",
            "task=auto",
            {"policy": "quality"},
            {"task": "chat", "policy": "quality"},
        )

    def assert_scope(self, operation, *, lookups, requests, hints):
        observed = self.run_probe(self.fresh_home(None), f"scope:{operation}")
        self.assertEqual(
            observed, {"lookups": lookups, "requests": requests, "hints": hints, "backed_off": False}
        )

    def test_A5_single_profile_with_real_secret_api(self):
        self.assert_scope("single", lookups=["launch"], requests=[["one", "launch"]], hints=["reason"])

    def test_A5_single_profile_when_secret_api_is_absent(self):
        self.assert_scope("api-absent", lookups=[], requests=[["one", "launch"]], hints=["reason"])

    def test_A5_scoped_key_wins_over_launch_environment(self):
        self.assert_scope("scoped", lookups=["alpha"], requests=[["one", "alpha"]], hints=["code"])

    def test_A5_overlapping_multiplexed_profiles_stay_isolated(self):
        self.assert_scope(
            "overlap",
            lookups=["alpha", "beta"],
            requests=[["one", "alpha"], ["two", "beta"]],
            hints=["code", "legal"],
        )

    def test_A7_missing_scoped_key_never_uses_launch_key(self):
        self.assert_scope("missing", lookups=["missing"], requests=[], hints=["chat"])

    def test_A7_unscoped_multiplexed_read_refuses_launch_key(self):
        self.assert_scope("refused", lookups=["refused"], requests=[], hints=["chat"])

    def test_A8_timed_out_worker_retains_its_origin_scope(self):
        self.assert_scope(
            "late",
            lookups=["alpha", "beta"],
            requests=[["one", "alpha"], ["two", "beta"]],
            hints=["chat", "legal", "chat", "legal"],
        )

    def picker(self, lane, field, action="none"):
        observed = self.run_probe(self.fresh_home("headers"), f"picker:{lane}:{field}:{action}")
        self.assertEqual(
            observed["before"], {"task": "code", "policy": "cost", "transport": "headers", **EXTRA_OPTIONS}
        )
        self.assertTrue(observed["reply"])
        self.assertNotIn("transport", observed["reply"].lower())
        return observed

    def assert_fallback(self, field, observed):
        valid_example = (
            "chat|code|summarise|classify|extract|rag|legal|reason|auto"
            if field == "task"
            else ("balanced|speed|cost|quality")
        )
        self.assertEqual(observed["writes"], 0)
        self.assertEqual(observed["after"], observed["before"])
        self.assertNotIn("invented invalid choice", observed["reply"].lower())
        self.assertRegex(observed["reply"], rf"/hyai\s+{field}\s+(?:<value>|(?:{valid_example})\b)")

    def test_R12_explicit_and_malformed_dispatch_without_prompt(self):
        lane = "legacy" if self.dispatch == "legacy" else "viewer"
        explicit = self.picker(lane, "explicit")
        self.assertEqual(explicit["prompts"], [])
        self.assertEqual(explicit["writes"], 1)
        self.assertEqual(explicit["after"], {**explicit["before"], "policy": "speed"})
        self.assertIn("policy=speed", explicit["reply"])
        malformed = self.picker(lane, "malformed")
        self.assertEqual(malformed["prompts"], [])
        self.assertEqual(malformed["writes"], 0)
        self.assertEqual(malformed["after"], malformed["before"])
        self.assertIn("Usage", malformed["reply"])

    def test_R14_no_picker_surface_falls_back_without_writing(self):
        lane = "legacy" if self.dispatch == "legacy" else "unbound"
        for field in ("task", "policy"):
            with self.subTest(field=field):
                observed = self.picker(lane, field)
                self.assertEqual(observed["prompts"], [])
                self.assert_fallback(field, observed)

    def test_picker_host_clarify_controls(self):
        for lane, action, end, value in (
            ("chat", "select", "resolved", "chosen"),
            ("chat", "cancel", "cancelled", None),
            ("viewer", "select", "resolved", "chosen"),
            ("viewer", "timeout", "timeout", None),
            ("viewer", "invalid", "resolved", None),
        ):
            with self.subTest(lane=lane, action=action):
                observed = self.picker(lane, "control", action)
                self.assertEqual(
                    observed["prompts"], [{"question": "Fixture question", "choices": ["Shown label"]}]
                )
                self.assertEqual(observed["lifecycle"], [end])
                self.assertEqual(observed["reply"], f"control={value}")
                self.assertEqual(observed["writes"], 0)
                self.assertEqual(observed["after"], observed["before"])

    def test_R15_scripted_selection_saves_value_and_preserves_other_settings(self):
        for lane, field, selected in (("chat", "task", "auto"), ("viewer", "policy", "quality")):
            with self.subTest(lane=lane, field=field):
                observed = self.picker(lane, field, "select")
                self.assertEqual(len(observed["prompts"]), 1, "real gateway did not present a clarify choice")
                self.assertEqual(observed["lifecycle"], ["resolved"])
                self.assertIn(f"{field}={selected}", observed["reply"])
                expected = {**observed["before"], field: selected}
                writes = 1
                if lane == "chat":
                    self.assertEqual(len(observed["sibling"]), 1)
                    self.assertIn("policy=quality", observed["sibling"][0])
                    expected["policy"] = "quality"
                    writes += 1
                self.assertEqual(observed["after"], expected)
                self.assertEqual(observed["writes"], writes)

    def test_R14_scripted_cancel_timeout_and_invalid_do_not_write(self):
        for lane, field, action, end in (
            ("chat", "policy", "cancel", "cancelled"),
            ("viewer", "task", "timeout", "timeout"),
            ("viewer", "policy", "invalid", "resolved"),
        ):
            with self.subTest(lane=lane, action=action):
                observed = self.picker(lane, field, action)
                self.assertEqual(len(observed["prompts"]), 1, "real gateway did not present a clarify choice")
                self.assertEqual(observed["lifecycle"], [end])
                self.assert_fallback(field, observed)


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
    # Older pins have no clarify API or shared dispatcher; they must instead run
    # the same text/explicit regressions against their real registered handler.
    required = REQUIRED_TESTS | (DISPATCH_PICKER_TESTS if args.dispatch == "dispatch" else set())
    suite = unittest.TestSuite(
        test
        for test in unittest.defaultTestLoader.loadTestsFromTestCase(RoutingResetIntegration)
        if isinstance(test, unittest.TestCase)
        and (args.dispatch == "dispatch" or test.id().rsplit(".", 1)[-1] not in DISPATCH_PICKER_TESTS)
    )
    methods = {test.id().rsplit(".", 1)[-1] for test in suite if isinstance(test, unittest.TestCase)}
    if missing := required - methods:
        parser.error(f"Missing required integration checks: {sorted(missing)}")
    print(
        f"Routing, auto-task and picker: pinned Hermes {args.revision}, command path={args.dispatch}",
        flush=True,
    )
    test_count = suite.countTestCases()
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.testsRun != test_count or result.skipped or result.expectedFailures:
        print(
            "Every discovered integration check must run without skips or expected failures", file=sys.stderr
        )
        return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--probe"]:
        _, _, operation, source, dispatch = sys.argv
        _probe(operation, Path(source), dispatch)
    else:
        sys.exit(main())
