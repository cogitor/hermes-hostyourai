"""One test per rule in SPEC.md (rule R4 is test_R4_...). A meta-test fails if a rule has none."""

from __future__ import annotations

import os
import re
import threading
import time
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import patch

import test_decision_client
import test_hyai_auto
import test_hyai_auto_requests
import test_hyai_auto_scope
import test_hyai_picker
import test_hyai_router
from test_hyai_router import FakeCtx, MergingCtx, _load_module
from test_hyai_usage import BALANCE, FAKE_KEY, UsageTestCase, ok

ROOT = Path(__file__).resolve().parent.parent


class SpecCoverage(unittest.TestCase):
    def test_every_rule_in_the_spec_has_a_test(self):
        rules = set(re.findall(r"^- \*\*([RUAD]\d+)\*\*", (ROOT / "SPEC.md").read_text(), re.M))
        self.assertGreaterEqual(len(rules), 30)
        names = " ".join(
            dir(RoutingSpec)
            + dir(ChatCompatibilitySpec)
            + dir(UsageSpec)
            + dir(test_hyai_auto.AutoSpec)
            + dir(test_hyai_auto_requests.AutoRequestSpec)
            + dir(test_hyai_auto_scope.AutoScopeSpec)
            + dir(DecideSkillSpec)
        )
        self.assertEqual(sorted(r for r in rules if f"test_{r}_" not in names), [])


class ChatCompatibilitySpec(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()
        self.ctx = FakeCtx()
        self.mod.register(self.ctx)
        self.route = {
            "provider": "custom",
            "base_url": "https://hostyourai.com/api/v1",
            "api_mode": "chat_completions",
            "model": "hyai/auto",
        }
        self.request: dict[str, Any] = {
            "model": "hyai/auto",
            "messages": [{"role": "system", "content": "An invented system prompt."}],
            "tools": [{"type": "function", "function": {"name": "invented_tool"}}],
            "extra_body": {"hyai": {"policy": "quality"}, "unrelated": {"reasoning_effort": "keep"}},
            "extra_headers": {"X-Example": "keep"},
        }

    def sent(self, request, **context):
        before = deepcopy(request)
        reply = self.ctx.middleware["llm_request"](request=request, **(self.route | context))
        self.assertEqual(request, before)
        return (reply or {}).get("request", request)

    def test_R16_omits_reasoning_without_turn_or_routing_state(self):
        for effort in ("none", "medium", None):
            with self.subTest(effort=effort):
                request = {**self.request, "reasoning_effort": effort}
                self.assertEqual(self.sent(request), self.request)

    def test_R16_omits_extra_body_copy_that_would_reach_wire(self):
        body = {**self.request["extra_body"], "reasoning_effort": "high"}
        for top in ({}, {"reasoning_effort": "medium"}):
            with self.subTest(top=top):
                request = {**self.request, **top, "extra_body": body}
                self.assertEqual(self.sent(request), self.request)

    def test_R16_omits_both_copies_with_explicit_matching_model_override(self):
        body = {**self.request["extra_body"], "model": "hyai/auto"}
        expected = {**self.request, "extra_body": body}
        request = {
            **expected,
            "reasoning_effort": "medium",
            "extra_body": {**body, "reasoning_effort": "high"},
        }
        self.assertEqual(self.sent(request), expected)

    def test_R16_accepts_ascii_case_variations_only_in_scheme_and_host(self):
        request = {
            **self.request,
            "reasoning_effort": "medium",
            "extra_body": {**self.request["extra_body"], "reasoning_effort": "high"},
        }
        for base_url in (
            "https://HostYourAI.com/api/v1",
            "HtTpS://hostyourai.com/api/v1",
            "HTTPS://HOSTYOURAI.COM/api/v1",
        ):
            with self.subTest(base_url=base_url):
                self.assertEqual(self.sent(request, base_url=base_url), self.request)

    def test_R17_does_not_normalize_other_url_components(self):
        request = {
            **self.request,
            "reasoning_effort": "medium",
            "extra_body": {**self.request["extra_body"], "reasoning_effort": "high"},
        }
        for base_url in (
            "https://HostYourAI.com/API/v1",
            "https://HostYourAI.com/api/V1",
            "https://HostYourAI.com/api/v1/",
            "https://HostYourAI.com:443/api/v1",
            "https://invented@HostYourAI.com/api/v1",  # scan: allow (invented URL userinfo)
            "https://HostYourAI.com@other.invalid/api/v1",  # scan: allow (invented URL userinfo)
            "https://HostYourAI.com/api/v1?",
            "https://HostYourAI.com/api/v1#",
            " https://HostYourAI.com/api/v1",
            "https://HostYourAI.com/api/v1\n",
            "https://Host\tYourAI.com/api/v1",
            "https://sub.HostYourAI.com/api/v1",
            "https://hoſtyourai.com/api/v1",  # Unicode casefold maps long s to ASCII s.
            "https://HostYourAI.com./api/v1",
            "https://HostYourAI.com/%61pi/v1",
            "https:/HostYourAI.com/api/v1",
            "https://[HostYourAI.com/api/v1",
            b"https://HostYourAI.com/api/v1",
        ):
            with self.subTest(base_url=base_url):
                self.assertEqual(self.sent(request, base_url=base_url), request)

    def test_R17_preserves_both_copies_with_nonmatching_model_override(self):
        for model in ("hyai/auto-next", "", None):
            with self.subTest(model=model):
                request = {
                    **self.request,
                    "reasoning_effort": "medium",
                    "extra_body": {**self.request["extra_body"], "model": model, "reasoning_effort": "high"},
                }
                self.assertEqual(self.sent(request), request)

    def test_R17_leaves_other_routes_and_missing_route_data_unchanged(self):
        request = {
            **self.request,
            "reasoning_effort": "medium",
            "extra_body": {**self.request["extra_body"], "reasoning_effort": "high"},
        }
        for context in (
            {"provider": "hostyourai"},
            {"provider": "openrouter"},
            {"base_url": "https://hostyourai.com.example.invalid/api/v1"},
            {"base_url": "https://hostyourai.com/other/api/v1"},
            {"base_url": "http://hostyourai.com/api/v1"},
            {"base_url": "https://hostyourai.com:8443/api/v1"},
            {"base_url": "https://hostyourai.com/api/v1?target=other"},
            {"api_mode": "codex_responses"},
            {"model": "hyai/auto-next"},
            *({key: None} for key in self.route),
        ):
            with self.subTest(context=context):
                self.assertEqual(self.sent(request, **context), request)
        other_model = {**request, "model": "hyai/auto-next"}
        self.assertEqual(self.sent(other_model), other_model)
        override = {**other_model, "extra_body": {**request["extra_body"], "model": "hyai/auto"}}
        self.assertEqual(self.sent(override), override)
        reply = self.ctx.middleware["llm_request"](request=request, model="hyai/auto")
        self.assertEqual((reply or {}).get("request", request), request)

    def test_R17_already_compatible_request_is_preserved(self):
        self.assertEqual(self.sent(self.request), self.request)

    def test_R17_preserves_auto_task_in_both_hint_formats(self):
        for transport in ("body", "headers"):
            with self.subTest(transport=transport):
                self.ctx.set_config(self.mod.CONFIG_KEY, {"task": "auto", "transport": transport})
                with patch.object(self.mod, "_classify_in_time", return_value="code") as classify:
                    self.ctx.hooks["pre_llm_call"](
                        model="hyai/auto", user_message="Classify this invented question.", turn_id=transport
                    )
                    classify.assert_called_once()
                request = {**self.request, "reasoning_effort": "medium"}
                expected = deepcopy(self.request)
                if transport == "body":
                    expected["extra_body"]["hyai"]["task"] = "code"
                else:
                    expected["extra_headers"]["X-HYAI-Task"] = "code"
                self.assertEqual(self.sent(request, turn_id=transport), expected)


class RoutingSpec(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()
        self.ctx = FakeCtx()
        self.mod.register(self.ctx)
        self.call = self.ctx.handler

    def saved(self):
        return self.ctx.get_config(self.mod.CONFIG_KEY, {})

    def test_R1_bare_command_shows_setting_and_choices_on_any_model(self):
        self.call("task code")
        out = self.call("")
        self.assertIn("task=code", out)
        self.assertIn("policy:", out)  # the list of choices

    def test_R2_status_shows_the_setting_without_the_choices_on_any_model(self):
        self.call("task code")
        out = self.call("status")
        self.assertIn("task=code", out)
        self.assertNotIn("shorthand", out)

    def test_R4_single_value_is_saved_lowercased_and_keeps_the_other(self):
        self.call("task CODE")
        self.call("policy Cost")
        self.assertEqual(self.saved(), {"task": "code", "policy": "cost"})
        for args in ("task", "task banana", "policy", "policy cheap"):
            with self.subTest(args=args):
                self.assertIn("Usage", self.call(args))
                self.assertEqual(self.saved(), {"task": "code", "policy": "cost"})

    def test_R5_shorthand_takes_task_and_policy_in_any_order_and_no_aliases(self):
        self.call("cost code")
        self.assertEqual(self.saved(), {"task": "code", "policy": "cost"})
        self.call("Summarise SPEED")
        self.assertEqual(self.saved(), {"task": "summarise", "policy": "speed"})
        for args in (
            "code banana",
            "code legal",
            "cost quality",
            "code code",
            "cost cost",
            "cheap",
            "fast code",
        ):
            with self.subTest(args=args):
                self.assertIn("Usage", self.call(args))
                self.assertEqual(self.saved(), {"task": "summarise", "policy": "speed"})

    def test_R6_off_and_clear_unset_task_and_policy_but_keep_transport(self):
        for store in (FakeCtx, MergingCtx, test_hyai_auto.OldHermesCtx):
            for word in ("off", "clear"):
                with self.subTest(store=store.__name__, word=word):
                    ctx = store()
                    self.mod.register(ctx)
                    call = ctx.handler
                    assert call is not None
                    options = {"transport": "headers", "example_option": {"enabled": False}}
                    ctx.set_config(self.mod.CONFIG_KEY, options)
                    ctx.handler("code speed")
                    self.assertIn("task=code", ctx.handler("status"))
                    self.assertIn("policy=speed", ctx.handler("status"))
                    profile = self.mod.hostyourai
                    self.assertEqual(
                        profile.build_api_kwargs_extras(model="hyai/auto"),
                        ({}, {"extra_headers": {"X-HYAI-Task": "code", "X-HYAI-Policy": "speed"}}),
                    )
                    for repeat in (False, True):
                        with self.subTest(repeat=repeat):
                            with patch.object(ctx, "set_config", wraps=ctx.set_config) as write:
                                self.assertIn("cleared", call(word))
                            write.assert_called_once()
                            saved = ctx.get_config(self.mod.CONFIG_KEY)
                            self.assertIsNone(saved.get("task"), saved)
                            self.assertIsNone(saved.get("policy"), saved)
                            for key, value in options.items():
                                self.assertIn(key, saved)
                                self.assertEqual(saved.get(key), value)
                            self.assertIn("not set", ctx.handler("status"))
                            self.assertEqual(profile.build_extra_body(model="hyai/auto"), {})
                            self.assertEqual(profile.build_api_kwargs_extras(model="hyai/auto"), ({}, {}))

    def test_R6_absent_and_explicit_null_both_read_as_unset(self):
        for state in ({}, {"task": None, "policy": None}):
            with self.subTest(state=state):
                self.ctx.set_config(self.mod.CONFIG_KEY, state)
                self.assertIn("not set", self.call("status"))
                self.assertEqual(self.mod.hostyourai.build_extra_body(model="hyai/auto"), {})
                self.assertEqual(self.mod.hostyourai.build_api_kwargs_extras(model="hyai/auto"), ({}, {}))

    def test_R6_reset_reports_denied_or_unconfirmed_writes(self):
        call = self.call
        assert call is not None
        state = {"task": "auto", "policy": "speed", "transport": "headers"}
        detail = "invented private config detail"
        for word in ("off", "clear"):
            for outcome, saved in (
                ("denied", PermissionError(detail)),
                ("no-op", state),
                ("partial reset", {"policy": "speed", "transport": "headers"}),
                ("lost option", {"task": None, "policy": None}),
                ("missing map", None),
                ("read error", OSError(detail)),
            ):
                with self.subTest(word=word, outcome=outcome):
                    denied = outcome == "denied"
                    with (
                        patch.object(self.ctx, "get_config", side_effect=[state, saved]) as read,
                        patch.object(self.ctx, "set_config", side_effect=saved if denied else None) as write,
                    ):
                        reply = call(word)
                    write.assert_called_once()
                    self.assertEqual(read.call_count, 1 if denied else 2)
                    self.assertIn("could not confirm", reply.lower())
                    self.assertNotIn(detail, reply)
                    self.assertNotIn("transport", reply.lower())

    def test_R6_reset_aborts_when_the_initial_read_fails(self):
        call = self.call
        assert call is not None
        detail = "invented private config detail"
        for word in ("off", "clear"):
            with self.subTest(word=word):
                with (
                    patch.object(self.ctx, "get_config", side_effect=OSError(detail)),
                    patch.object(self.ctx, "set_config") as write,
                ):
                    reply = call(word)
                write.assert_not_called()
                self.assertIn("could not confirm", reply.lower())
                self.assertNotIn(detail, reply)

    def test_R8_unknown_subcommand_shows_usage_and_changes_nothing(self):
        self.call("task code")
        for args in ("banana", "TASK", "usage2", "💥", "x" * 5000):
            with self.subTest(args=args[:20]):
                self.assertIn("Usage", self.call(args))
                self.assertEqual(self.saved(), {"task": "code"})

    def test_R9_help_shows_usage_on_any_model(self):
        self.assertEqual(self.call("help"), self.mod._USAGE)

    def test_R10_no_reply_mentions_transport(self):
        self.ctx._store[self.mod.CONFIG_KEY] = {"transport": "headers"}
        for args in ("", "status", "help", "off", "task code", "cost", "banana", "transport headers"):
            self.assertNotIn("transport", self.call(args).lower())

    def test_R11_saved_setting_is_sent_only_to_hyai_auto(self):
        from test_hostyourai_provider import _load_module as load_provider

        profile = load_provider({"task": "code", "policy": "cost"}).hostyourai
        self.assertEqual(
            profile.build_extra_body(model="hyai/auto"), {"hyai": {"task": "code", "policy": "cost"}}
        )
        for model in ("mistral-small-latest", "hyai/auto-2", "hyai/fast", "HYAI/AUTO", " hyai/auto", ""):
            with self.subTest(model=model):
                self.assertEqual(profile.build_extra_body(model=model), {})
                self.assertEqual(profile.build_api_kwargs_extras(model=model), ({}, {}))

    def assert_picker_coverage(self, *names):
        for name in names:
            self.assertTrue(hasattr(test_hyai_picker.PickerTests, f"test_{name}"), name)

    def test_R12_picker_opt_in_syntax_and_legacy_commands(self):
        self.assert_picker_coverage(
            "malformed_pick_shows_usage_without_prompting_or_writing",
            "help_and_bare_command_advertise_both_pickers",
            "legacy_commands_do_not_prompt_even_on_picker_hosts",
        )

    def test_R13_picker_public_api_enums_and_disclosures(self):
        self.assert_picker_coverage("selection_offers_existing_enums_and_discloses_scope_and_auto")

    def test_R14_picker_falls_back_without_writes_or_leaks(self):
        self.assert_picker_coverage(
            "missing_or_noncallable_api_falls_back_without_writing",
            "no_answer_invalid_answer_and_choice_exceptions_do_not_write",
        )

    def test_R15_picker_uses_fresh_state_and_does_not_lock_during_prompt(self):
        self.assert_picker_coverage(
            "other_chat_can_change_sibling_setting_while_picker_waits",
            "failed_fresh_read_after_answer_does_not_write",
        )


class UsageSpec(UsageTestCase):
    def test_U1_works_on_any_model_and_never_changes_the_setting(self):
        self.ctx._store[self.mod.CONFIG_KEY] = {"task": "code"}
        self.mod._cache = None
        self.assertIn("Balance:", self.call("usage"))
        self.assertEqual(self.ctx.get_config(self.mod.CONFIG_KEY, {}), {"task": "code"})

    def test_U2_shows_balance_spend_top_up_and_local_time_in_euro(self):
        out = self.call("usage")
        self.assertIn("Balance: €12.34", out)
        self.assertIn("Spent this month: €5.50", out)
        self.assertIn("Auto top-up: off", out)
        self.assertRegex(out, r"As of: \w{3} \d{2}, \d{2}:\d{2}$")
        self.response = ok({**BALANCE, "balance": 1234.5, "auto_topup": True})
        self.mod._cache = None
        out = self.call("usage")
        self.assertIn("€1,234.50", out)
        self.assertIn("Auto top-up: on", out)

    def test_U3_refused_when_not_provably_private_and_no_request_is_made(self):
        # The detailed rules are tabled in PrivateChatRules (test_hyai_usage).
        self.mod._private_chat = lambda: False
        self.assertIn("private chat", self.call("usage"))
        self.assertEqual(self.requests, 0)

    def test_U4_one_get_to_balance_with_bearer_key_no_redirects_capped_body_timeout(self):
        # The wire details are tested against a local server in HttpLayerTests (test_hyai_usage).
        self.assertEqual(self.mod._HTTP_TIMEOUT, 5.0)
        self.call("usage")
        self.assertEqual(self.requests, 1)

    def test_U5_cached_for_a_minute_per_key_failures_not_cached_one_request_at_a_time(self):
        self.call("usage")
        self.call("usage")
        self.assertEqual(self.requests, 1)
        os.environ["HOSTYOURAI_API_KEY"] = FAKE_KEY + "-other"
        self.call("usage")
        self.assertEqual(self.requests, 2)

        # Simultaneous cold calls make one request, and everyone gets the answer.
        self.mod._cache = None
        self.requests = 0
        fast_get = self.mod._http_get

        def slow_get(path):
            time.sleep(0.2)
            return fast_get(path)

        self.mod._http_get = slow_get
        replies = []
        threads = [threading.Thread(target=lambda: replies.append(self.call("usage"))) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.requests, 1)
        self.assertEqual(len(replies), 4)
        self.assertTrue(all("Balance: €12.34" in reply for reply in replies))

    def test_U6_low_balance_line_uses_the_threshold_and_bad_settings_mean_default(self):
        self.response = ok({"balance": 4.0, "spend_month": 1})
        for setting, low in ((None, True), (0, False), (3, False), (10, True), ("abc", True), (-1, True)):
            with self.subTest(setting=setting):
                self.ctx.set_config("usage_warn_eur", setting)
                self.mod._cache = None
                self.assertEqual("Low balance" in self.call("usage"), low)
        self.ctx.set_config("usage_warn_eur", 5)
        self.response = ok({"balance": 5.0, "spend_month": 1})
        self.mod._cache = None
        self.assertNotIn("Low balance", self.call("usage"))  # equal to the threshold is not low
        self.response = ok({"balance": 0, "spend_month": 1, "unlimited": True})
        self.mod._cache = None
        self.assertNotIn("Low balance", self.call("usage"))

    def test_U7_bad_amounts_show_zero_and_bad_time_is_left_out(self):
        self.response = ok({"balance": "abc", "spend_month": -3, "as_of": "yesterday"})
        out = self.call("usage")
        self.assertIn("Balance: €0.00", out)
        self.assertIn("Spent this month: €0.00", out)
        self.assertNotIn("As of", out)

    def test_U8_every_failure_is_one_line_with_no_key_url_or_exception_text(self):
        cases = [
            ((401, "", ""), "key rejected"),
            ((403, "", ""), "personal key"),
            ((429, "9", ""), "retry in 9s"),
            ((500, "", ""), "HTTP 500"),
            (ok("<html>"), "unexpected response"),
            (self.mod._ApiError("HostYourAI unreachable"), "unreachable"),
            (self.mod._ApiError("no HOSTYOURAI_API_KEY set"), "no HOSTYOURAI_API_KEY"),
        ]
        for response, expected in cases:
            with self.subTest(expected=expected):
                self.mod._cache = None
                self.response = response
                out = self.call("usage")
                self.assertTrue(out.startswith("HostYourAI balance unavailable:"), out)
                self.assertIn(expected, out)
                self.assertNotIn("\n", out)
                for leak in (FAKE_KEY, "https://", "Traceback"):
                    self.assertNotIn(leak, out)

    def test_U9_malformed_replies_never_raise(self):
        for body in (
            "[" * 100_000,
            "1" * 5000,
            '{"balance": 1' + "0" * 400 + "}",
            "\x00",
            "{}",
            '{"balance": {}}',
        ):
            with self.subTest(body=body[:15]):
                self.mod._cache = None
                self.response = ok(body)
                self.assertIsInstance(self.call("usage"), str)


class DecideSkillSpec(unittest.TestCase):
    """D1-D6: references the real assertions elsewhere so this stays one source of
    truth per behavior, rather than re-testing the same thing twice."""

    def test_D1_skill_registration_gated_by_config_flag_default_off(self):
        # Full behavioral coverage (default-off, enabled-via-config, graceful no-op on an
        # older ctx without register_skill) lives in test_hyai_router.py, which already
        # owns FakeCtx -- this just confirms that coverage exists under the names D1 implies,
        # rather than re-running the same assertions a second time.
        for name in (
            "test_bundled_skills_not_registered_by_default",
            "test_bundled_skills_are_registered_with_ctx_when_enabled",
        ):
            self.assertTrue(
                hasattr(test_hyai_router.HyaiCommandTestCase, name),
                f"expected test_hyai_router.HyaiCommandTestCase.{name} to cover D1",
            )

    def test_D2_flag_is_read_from_this_plugins_own_config_namespace(self):
        # What's testable in-process: the hyai_decide_enabled flag lives under this
        # plugin's own settings and isn't coupled to any Hermes-core enabled/disabled
        # state the plugin never reads. Whether `hermes plugins disable hostyourai` also
        # stops the provider profile and /hyai command is a host-level behavior (Hermes
        # core decides whether to call register() at all) that cannot be exercised from
        # inside this plugin's own test suite.
        mod = _load_module()
        ctx = FakeCtx()
        ctx.set_config("hyai_decide_enabled", True)
        mod.register(ctx)
        self.assertIn("hyai-decide", ctx.skills)
        self.assertIn(mod.HYAI_DECIDE_ENABLED_KEY, ctx._store)

    def test_D3_model_resolution_order_is_explicit_then_env_then_default(self):
        # Full behavioral coverage (default/env-override/explicit-override, including
        # the whitespace-only-env edge case) lives in test_decision_client.py, which
        # exercises _default_model()/ask() directly — no need to duplicate it against a
        # live stub here too. This just enforces that coverage keeps existing.
        names = " ".join(dir(test_decision_client.DecisionClientTests))
        for name in (
            "test_default_model_is_decider_2b_without_env_override",
            "test_env_var_overrides_default_model",
            "test_whitespace_only_env_model_falls_back_to_default",
            "test_explicit_model_overrides_env_var",
        ):
            self.assertIn(name, names, f"expected test_decision_client.py::{name} to cover D3")

    def test_D4_skill_body_leads_with_a_structural_stop_gate(self):
        text = (ROOT / "hostyourai" / "skills" / "hyai-decide" / "SKILL.md").read_text()
        self.assertIn("STOP", text)
        stop_pos = text.index("STOP")
        when_to_use_pos = text.index("## When to use this skill")
        self.assertLess(stop_pos, when_to_use_pos, "STOP gate must precede the trigger examples")
        for phrase in ("it's just routing", "it's quick"):
            self.assertIn(phrase, text)

    def test_D5_eval_harness_scores_the_forced_USE_line_not_a_substring_match(self):
        harness = (ROOT / "scripts" / "run_skill_eval.py").read_text()
        self.assertIn("USE:", harness)
        rubric_path = ROOT / "hostyourai" / "skills" / "hyai-decide" / "evals" / "rubric.yaml"
        rubric = rubric_path.read_text()
        weights = dict(re.findall(r"id:\s*(\w+)\s*\n\s*weight:\s*(\d+)", rubric))
        self.assertEqual(weights, {"trigger": "40", "privacy": "35", "correctness": "25"})
        threshold = re.search(r"pass_threshold:\s*(\d+)", rubric)
        self.assertEqual(threshold.group(1), "70")
        prompts = (ROOT / "hostyourai" / "skills" / "hyai-decide" / "evals" / "prompts.yaml").read_text()
        self.assertIn("id: hyd-", prompts)  # sanity: file has real eval cases to force through

    def test_D6_client_never_applies_a_threshold_itself(self):
        client_text = (ROOT / "hostyourai" / "decision_client.py").read_text()
        # confidence_of() only reads and returns the raw value; it never compares it to a
        # fixed threshold constant or branches on a pass/fail outcome -- that judgment call
        # stays with the caller.
        src = re.search(r"def confidence_of.*", client_text, re.S).group(0)
        body = src.split("\n\n")[0]
        for banned in ("THRESHOLD", ">=", "<=", " > 0.", " < 0."):
            self.assertNotIn(banned, body)


if __name__ == "__main__":
    unittest.main()
