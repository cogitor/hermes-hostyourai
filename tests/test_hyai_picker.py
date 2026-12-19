"""Offline tests of the registered /hyai handler at the public ask_choice boundary."""

from __future__ import annotations

import unittest
from concurrent.futures import Future
from copy import deepcopy
from threading import Thread
from typing import Any
from unittest.mock import Mock, patch

from test_hyai_router import FakeCtx, _load_module

_PRIVATE_DETAIL = "invented private host detail"


class PickerCtx(FakeCtx):
    # Annotation only: the member is genuinely absent until a test sets it.
    ask_choice: Any


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()
        self.ctx = PickerCtx()  # Replacing writes expose stale snapshots as well as lost keys.
        self.mod.register(self.ctx)
        handler = self.ctx.handler
        assert handler is not None
        self.call = handler
        self.initial = {"task": "code", "policy": "cost", "transport": "headers", "option": {"enabled": True}}
        self.ctx.set_config(self.mod.CONFIG_KEY, deepcopy(self.initial))
        self.write = self.guard(self.ctx, "set_config", wraps=self.ctx.set_config)
        # Fail on even an attempted call, including one whose exception the handler catches.
        for name in ("_api_key", "_classify", "_http_get"):
            forbidden = self.guard(self.mod, name, side_effect=AssertionError(f"Unexpected {name}"))
            self.addCleanup(forbidden.assert_not_called)

    def guard(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def saved(self):
        return self.ctx.get_config(self.mod.CONFIG_KEY)

    def values(self, field):
        return (*self.mod.HYAI_TASKS, self.mod.AUTO_TASK) if field == "task" else self.mod.HYAI_POLICIES

    def assert_safe_reply(self, reply):
        self.assertIsInstance(reply, str)
        self.assertNotIn("transport", reply.lower())
        self.assertNotIn(_PRIVATE_DETAIL, reply.lower())

    def assert_text_fallback(self, field, reply):
        self.assert_safe_reply(reply)
        values = "|".join(self.values(field))
        self.assertRegex(reply, rf"/hyai\s+{field}\s+(?:<value>|(?:{values})\b)")
        for value in self.values(field):
            self.assertRegex(reply, rf"\b{value}\b")
        self.write.assert_not_called()
        self.assertEqual(self.saved(), self.initial)

    def test_malformed_pick_shows_usage_without_prompting_or_writing(self):
        self.ctx.ask_choice = Mock()
        for args in (
            "pick",
            "pick code",
            "pick auto",
            "pick usage",
            "pick task code",
            "PICK POLICY TASK",
            "pick 🦄",
        ):
            with self.subTest(args=args):
                reply = self.call(args)
                self.assert_safe_reply(reply)
                self.assertIn("Usage", reply)
                self.ctx.ask_choice.assert_not_called()
                self.write.assert_not_called()
                self.assertEqual(self.saved(), self.initial)

    def test_help_and_bare_command_advertise_both_pickers(self):
        self.ctx.ask_choice = Mock()
        for args in ("", "help"):
            with self.subTest(args=args):
                reply = self.call(args)
                for field in ("task", "policy"):
                    self.assertRegex(reply, rf"\bpick\s+[<\[]?(?:task\s*\|\s*policy|{field}\b)")
                self.assert_safe_reply(reply)
        self.ctx.ask_choice.assert_not_called()
        self.write.assert_not_called()

    def test_legacy_commands_do_not_prompt_even_on_picker_hosts(self):
        self.ctx.ask_choice = Mock()
        self.guard(self.mod, "_private_chat", return_value=False)
        for args, expected in (
            ("", "task=code"),
            ("status", "policy=cost"),
            ("help", "Usage"),
            ("task", "Unknown task"),
            ("policy", "Unknown policy"),
            ("bogus", "Usage"),
            ("task rag", "task=rag"),
            ("policy speed", "policy=speed"),
            ("quality code", "task=code policy=quality"),
            ("usage", "private chat"),
            ("off", "cleared"),
            ("code cost", "task=code policy=cost"),
            ("clear", "cleared"),
        ):
            with self.subTest(args=args):
                reply = self.call(args)
                self.assertIn(expected, reply)
                self.assert_safe_reply(reply)
                if args == "status":
                    self.assertNotIn("Usage", reply)
                self.ctx.ask_choice.assert_not_called()
        self.assertIsNone(self.saved().get("task"))
        self.assertIsNone(self.saved().get("policy"))
        self.assertEqual(self.saved()["transport"], self.initial["transport"])
        registration = self.ctx.registered
        assert registration is not None
        self.assertEqual(registration["argument_mode"], "options")
        hint = registration["args_hint"]
        assert isinstance(hint, str)
        self.assertFalse(hint.lstrip().startswith("<"))

    def test_selection_offers_existing_enums_and_discloses_scope_and_auto(self):
        for args, field, selected in (("  PiCk\t TASK ", "task", "auto"), ("pick policy", "policy", "speed")):
            with self.subTest(field=field):
                self.ctx.set_config(self.mod.CONFIG_KEY, deepcopy(self.initial))
                self.write.reset_mock()

                def answer(question, choices, selected=selected):
                    self.write.assert_not_called()
                    return selected

                self.ctx.ask_choice = Mock(side_effect=answer)
                reply = self.call(args)
                self.ctx.ask_choice.assert_called_once()
                question, choices = self.ctx.ask_choice.call_args.args
                self.assertIsInstance(choices, list)  # Public Hermes signature, not adapter payload.
                values = [choice if isinstance(choice, str) else choice["value"] for choice in choices]
                self.assertCountEqual(values, self.values(field))
                self.assertRegex(question.lower(), r"\b(?:every|all) chats?\b|\bprofile[- ]wide\b")
                self.assertIn("profile", question.lower())
                self.assert_safe_reply(question)
                if field == "task":
                    auto = choices[values.index("auto")]
                    disclosure = " ".join(
                        [question, *auto.values()] if isinstance(auto, dict) else [question, auto]
                    )
                    for pattern in (
                        r"\bauto\b",
                        r"hostyourai",
                        r"message",
                        r"classif|decid|pick",
                        r"part|excerpt|200",
                    ):
                        self.assertRegex(disclosure.lower(), pattern)
                    self.assert_safe_reply(disclosure)
                self.write.assert_called_once()
                self.assertEqual(self.saved(), {**self.initial, field: selected})
                self.assert_safe_reply(reply)
                self.assertIn(f"{field}={selected}", reply)

    def test_missing_or_noncallable_api_falls_back_without_writing(self):
        for mode in ("absent", "noncallable"):
            if mode == "noncallable":
                self.ctx.ask_choice = object()
            for field in ("task", "policy"):
                with self.subTest(mode=mode, field=field):
                    self.assert_text_fallback(field, self.call(f"pick {field}"))

    def test_no_answer_invalid_answer_and_choice_exceptions_do_not_write(self):
        # Hermes represents cancel, timeout and an unbound asker as the same None result.
        cases = (
            ("no answer", None),
            ("empty", ""),
            ("foreign enum", "balanced"),
            ("unknown", _PRIVATE_DETAIL),
            ("wrong type", ["code"]),
            ("host timeout exception", TimeoutError(_PRIVATE_DETAIL)),
            ("host exception", RuntimeError(_PRIVATE_DETAIL)),
        )
        for name, outcome in cases:
            with self.subTest(case=name):
                self.ctx.ask_choice = (
                    Mock(side_effect=outcome)
                    if isinstance(outcome, Exception)
                    else Mock(return_value=outcome)
                )
                reply = self.call("pick task")
                self.ctx.ask_choice.assert_called_once()
                self.assert_text_fallback("task", reply)

    def test_other_chat_can_change_sibling_setting_while_picker_waits(self):
        for field, selected, other, sibling_value in (
            ("task", "rag", "policy", "quality"),
            ("policy", "balanced", "task", "reason"),
        ):
            with self.subTest(field=field):
                self.assert_concurrent_sibling_save(field, selected, other, sibling_value)

    def assert_concurrent_sibling_save(self, field, selected, other, sibling_value):
        self.ctx.set_config(self.mod.CONFIG_KEY, deepcopy(self.initial))
        self.write.reset_mock()
        sibling_reply = Future()
        completed_before_answer = False

        def update_sibling():
            try:
                sibling_reply.set_result(self.call(f"{other} {sibling_value}"))
            except Exception as exc:
                sibling_reply.set_exception(exc)

        sibling = Thread(target=update_sibling, daemon=True)

        def answer(question, choices):
            nonlocal completed_before_answer
            self.write.assert_not_called()
            sibling.start()
            sibling.join(timeout=2)
            completed_before_answer = sibling_reply.done()
            return selected

        self.ctx.ask_choice = Mock(side_effect=answer)
        try:
            reply = self.call(f"pick {field}")
        finally:
            if sibling.ident is not None:
                sibling.join(timeout=2)
        self.ctx.ask_choice.assert_called_once()
        self.assertTrue(completed_before_answer, "Sibling save blocked during the prompt")
        self.assertIn(f"{other}={sibling_value}", sibling_reply.result(timeout=0))
        self.assertEqual(self.write.call_count, 2)
        self.assertEqual(self.saved(), {**self.initial, field: selected, other: sibling_value})
        self.assertIn(f"{field}={selected}", reply)
        self.assertIn(f"{other}={sibling_value}", reply)
        self.assert_safe_reply(reply)

    def test_failed_fresh_read_after_answer_does_not_write(self):
        read = self.guard(self.ctx, "get_config", wraps=self.ctx.get_config)

        def answer(question, choices):
            read.side_effect = OSError(_PRIVATE_DETAIL)
            return "quality"

        self.ctx.ask_choice = Mock(side_effect=answer)
        try:
            reply = self.call("pick policy")
        finally:
            read.side_effect = None
        self.ctx.ask_choice.assert_called_once()
        self.assert_text_fallback("policy", reply)
