"""A5/A7/A8/A13 exploratory QA: late classifier workers across overlapping profile scopes.

Every scenario runs the registered pre_llm_call hook and llm_request middleware with the real
classifier worker and key lookup; only the secret store and the HTTP opener are synthetic.
"""

import io
import json
import os
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from email.message import Message
from unittest import mock

from test_hyai_router import FakeCtx, _load_module
from test_secret_scope import _stub_scope

KEY_NAME = "HOSTYOURAI_API_KEY"
KEYS = {label: f"qa-fixture-value-{label}" for label in ("launch", "alpha", "beta", "gamma")}
CHOICES = {"launch": "reason", "alpha": "code", "beta": "legal", "gamma": "summarise"}
PROMPTS = {turn: f"Invented QA classifier input for turn {turn}." for turn in ("one", "two", "three")}
UNBOUND = object()
REFUSED = object()
SHORT = 300  # ms: the budget a blocked worker always exceeds
LONG = 5000  # ms: a budget an unblocked worker always meets


class LateWorkerScopeQA(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {KEY_NAME: KEYS["launch"]}))
        self.active = ContextVar("qa_synthetic_profile", default=UNBOUND)
        self.leak_probe = ContextVar("qa_worker_write", default="untouched")
        stack.enter_context(_stub_scope(self.get_secret))
        self.mod = _load_module()
        self.ctx = FakeCtx()
        self.mod.register(self.ctx)
        self.ctx.set_config(self.mod.CONFIG_KEY, {"task": "auto"})
        self.budget(LONG)
        self.multiplexed = False
        self.blocked_labels = set()  # profiles whose key lookup waits for self.release
        self.release = threading.Event()
        self.waiting = []  # (label, worker thread) blocked in a lookup
        self.waiting_changed = threading.Condition()
        self.lookups = []
        self.requests = []
        self.failures = {}  # profile label -> exception raised by the transport
        self.lock = threading.Lock()
        stack.enter_context(mock.patch.object(self.mod._OPENER, "open", self.open_request))
        self.addCleanup(self.join_waiting)

    def budget(self, timeout_ms):
        self.ctx.set_config("hyai_auto", {"timeout_ms": timeout_ms})

    @contextmanager
    def profile(self, state):
        binding = self.active.set(state)
        try:
            yield
        finally:
            self.active.reset(binding)

    def label(self, state):
        if state is UNBOUND:
            return "unbound"
        if state is REFUSED:
            return "refused"
        return "missing" if state is None else state

    def get_secret(self, name, default=None):
        state = self.active.get()
        label = self.label(state)
        # A worker writing context must never change what its caller sees afterwards.
        self.leak_probe.set(f"written-by-{label}")
        if label in self.blocked_labels:
            with self.waiting_changed:
                self.waiting.append((label, threading.current_thread()))
                self.waiting_changed.notify_all()
            if not self.release.wait(7):
                raise AssertionError("blocked lookup was never released")
        with self.lock:
            self.lookups.append(label)
        if state is REFUSED or (state is UNBOUND and self.multiplexed):
            raise RuntimeError(" ".join((*KEYS.values(), *PROMPTS.values())))
        if state is UNBOUND:
            return os.environ.get(name, default)
        return KEYS.get(state, default) if name == KEY_NAME else default

    def open_request(self, request, *, timeout):
        # Keep only fixture labels, never raw credentials, headers or prompt text, in assertions.
        header = request.get_header("Authorization")
        profile = next((label for label, key in KEYS.items() if header == f"Bearer {key}"), "unknown")
        prompt = json.loads(request.data)["state"]["prompt"]
        turn = next((label for label, text in PROMPTS.items() if text == prompt), "unknown")
        with self.lock:
            self.requests.append((turn, profile))
        if profile in self.failures:
            raise self.failures[profile]
        body = {"answers": {"task": {"choice": CHOICES.get(profile, "chat"), "confidence": 0.95}}}
        return io.BytesIO(json.dumps(body).encode())

    def classify_turn(self, turn):
        self.ctx.hooks["pre_llm_call"](turn_id=turn, model="hyai/auto", user_message=PROMPTS[turn])
        return self.task_hint(turn)

    def classify_as(self, state, turn):
        with self.profile(state):
            return self.classify_turn(turn)

    def task_hint(self, turn):
        result = self.ctx.middleware["llm_request"](request={}, turn_id=turn, model="hyai/auto")
        return (result or {}).get("request", {}).get("extra_body", {}).get("hyai", {}).get("task")

    def wait_for_blocked(self, count):
        with self.waiting_changed:
            ok = self.waiting_changed.wait_for(lambda: len(self.waiting) >= count, timeout=5)
        self.assertTrue(ok, "classifier lookups did not reach the blocking point")

    def join_waiting(self):
        self.release.set()
        for _, worker in self.waiting:
            if worker is not threading.current_thread():
                worker.join(5)

    def finish_late_workers(self):
        self.release.set()
        self.join_waiting()
        self.assertFalse(any(worker.is_alive() for _, worker in self.waiting), "late workers must finish")

    def test_A8_overlapping_timeouts_keep_each_origin_scope_and_spare_the_next_profile(self):
        self.multiplexed = True
        self.blocked_labels = {"alpha", "beta"}
        self.budget(SHORT)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(self.classify_as, "alpha", "one"),
                pool.submit(self.classify_as, "beta", "two"),
            ]
            early = [future.result(timeout=7) for future in futures]
        self.wait_for_blocked(2)
        self.assertEqual((early, self.requests), (["chat", "chat"], []))
        self.assertEqual(self.mod._last_auto[0], "chat")

        # A third profile classifies normally while both earlier workers are still blocked.
        self.budget(LONG)
        third = self.classify_as("gamma", "three")
        self.assertEqual((third, self.requests), ("summarise", [("three", "gamma")]))

        self.finish_late_workers()
        self.assertEqual(sorted(self.requests), [("one", "alpha"), ("three", "gamma"), ("two", "beta")])
        self.assertEqual(
            [self.task_hint(turn) for turn in ("one", "two", "three")], ["chat", "chat", "summarise"]
        )
        # A late answer replaces neither a turn's fallback nor the last shown result (A10).
        self.assertEqual(self.mod._last_auto, ("summarise", False))
        self.assertEqual(self.mod._backoff_until, 0)

    def test_A7_A8_late_worker_with_missing_scoped_key_sends_nothing(self):
        self.blocked_labels = {"missing"}
        self.budget(SHORT)
        self.assertEqual(self.classify_as(None, "one"), "chat")
        self.wait_for_blocked(1)
        self.finish_late_workers()
        self.assertEqual((self.lookups, self.requests, self.mod._backoff_until), (["missing"], [], 0))
        self.assertEqual(self.task_hint("one"), "chat")

    def test_A7_A8_late_worker_with_refused_scope_sends_nothing(self):
        self.multiplexed = True
        self.blocked_labels = {"refused"}
        self.budget(SHORT)
        with self.assertLogs(level="DEBUG") as logs:
            self.assertEqual(self.classify_as(REFUSED, "one"), "chat")
            self.wait_for_blocked(1)
            self.finish_late_workers()
        self.assertEqual((self.lookups, self.requests, self.mod._backoff_until), (["refused"], [], 0))
        self.assert_logs_omit_fixture_data(logs.output)

    def test_A8_A13_late_service_error_starts_no_pause_and_logs_nothing_sensitive(self):
        self.blocked_labels = {"alpha"}
        self.failures["alpha"] = urllib.error.HTTPError(
            "https://invalid.example/" + KEYS["alpha"], 503, PROMPTS["one"], Message(), None
        )
        self.budget(SHORT)
        with self.assertLogs(level="DEBUG") as logs:
            self.assertEqual(self.classify_as("alpha", "one"), "chat")
            self.wait_for_blocked(1)
            self.finish_late_workers()
            self.assertEqual(self.requests, [("one", "alpha")])
            self.assertEqual(
                self.mod._backoff_until, 0, "the turn timed out; its late failure is not a pause"
            )
            self.budget(LONG)
            self.assertEqual(self.classify_as("beta", "two"), "legal")
        self.assertEqual(self.requests, [("one", "alpha"), ("two", "beta")])
        self.assert_logs_omit_fixture_data(logs.output)

    def test_A7_A13_service_error_is_sent_once_then_pauses_without_retry(self):
        self.failures["alpha"] = urllib.error.HTTPError(
            "https://invalid.example/", 503, "Service Unavailable", Message(), None
        )
        before = time.monotonic()
        self.assertEqual(self.classify_as("alpha", "one"), "chat")
        after = time.monotonic()
        self.assertEqual(self.requests, [("one", "alpha")], "no retry after a service error")
        self.assertGreaterEqual(self.mod._backoff_until, before + 60)
        self.assertLessEqual(self.mod._backoff_until, after + 75)
        # The pause is process-wide (A13): a different profile sends nothing during it.
        self.assertEqual(self.classify_as("beta", "two"), "chat")
        self.assertEqual((self.lookups, self.requests), (["alpha"], [("one", "alpha")]))

    def test_A8_worker_context_writes_do_not_reach_the_caller(self):
        for budget, state, turn in ((LONG, "alpha", "one"), (SHORT, "beta", "two")):
            with self.subTest(budget=budget):
                self.blocked_labels = {"beta"}
                self.budget(budget)
                self.classify_as(state, turn)
                self.assertEqual(self.leak_probe.get(), "untouched")
        self.wait_for_blocked(1)
        self.finish_late_workers()
        self.assertEqual(self.leak_probe.get(), "untouched")
        self.assertEqual(sorted(self.requests), [("one", "alpha"), ("two", "beta")])

    def test_A5_A8_single_profile_late_worker_uses_launch_environment(self):
        self.blocked_labels = {"unbound"}
        self.budget(SHORT)
        self.assertEqual(self.classify_turn("one"), "chat")
        self.wait_for_blocked(1)
        self.blocked_labels = set()
        self.budget(LONG)
        self.assertEqual(self.classify_turn("two"), "reason")
        self.finish_late_workers()
        self.assertEqual(sorted(self.requests), [("one", "launch"), ("two", "launch")])
        self.assertEqual([self.task_hint("one"), self.task_hint("two")], ["chat", "reason"])

    def assert_logs_omit_fixture_data(self, records):
        self.assertTrue(
            all(value not in record for record in records for value in (*KEYS.values(), *PROMPTS.values())),
            "logs disclosed synthetic fixture data",
        )


if __name__ == "__main__":
    unittest.main()
