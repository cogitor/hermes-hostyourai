"""A5/A7/A8: exercise real classifier workers with synthetic context-local credentials."""

import io
import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from unittest import mock

from test_hyai_router import FakeCtx, _load_module
from test_secret_scope import _no_scope, _stub_scope

KEYS = {label: f"fixture-value-for-{label}" for label in ("launch", "alpha", "beta")}
CHOICES = {"launch": "reason", "alpha": "code", "beta": "legal"}
PROMPTS = {label: f"Invented classifier input for turn {label}." for label in ("one", "two")}
KEY_NAME = "HOSTYOURAI_API_KEY"
UNBOUND = object()
REFUSED = object()


class AutoScopeSpec(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {KEY_NAME: KEYS["launch"]}))
        self.active = ContextVar("synthetic_profile", default=UNBOUND)
        stack.enter_context(_stub_scope(self.get_secret))
        self.mod = _load_module()
        self.ctx = FakeCtx()
        self.mod.register(self.ctx)
        self.ctx.set_config(self.mod.CONFIG_KEY, {"task": "auto"})
        self.ctx.set_config("hyai_auto", {"timeout_ms": 5000})
        self.lookup_gate = lambda: None
        self.multiplexed = False
        self.requests = []
        self.transport_error = None
        stack.enter_context(mock.patch.object(self.mod._OPENER, "open", self.open_request))

    @contextmanager
    def profile(self, state):
        binding = self.active.set(state)
        try:
            yield
        finally:
            self.active.reset(binding)

    def get_secret(self, name):
        self.lookup_gate()
        state = self.active.get()
        if state is REFUSED or (state is UNBOUND and self.multiplexed):
            raise RuntimeError(" ".join((*KEYS.values(), *PROMPTS.values())))
        if state is UNBOUND:
            return os.environ.get(name)
        return KEYS.get(state) if name == KEY_NAME else None

    def open_request(self, request, *, timeout):
        # Keep only fixture labels, never raw credentials, headers or prompt text in assertions.
        header = request.get_header("Authorization")
        profile = next((label for label, key in KEYS.items() if header == f"Bearer {key}"), "unknown")
        prompt = json.loads(request.data)["state"]["prompt"]
        turn = next((label for label, text in PROMPTS.items() if text == prompt), "unknown")
        self.requests.append((turn, profile))
        if self.transport_error is not None:
            raise self.transport_error
        body = {"answers": {"task": {"choice": CHOICES.get(profile, "chat"), "confidence": 0.95}}}
        return io.BytesIO(json.dumps(body).encode())

    def classify_turn(self, turn):
        self.ctx.hooks["pre_llm_call"](turn_id=turn, model="hyai/auto", user_message=PROMPTS[turn])
        return self.task_hint(turn)

    def task_hint(self, turn):
        result = self.ctx.middleware["llm_request"](request={}, turn_id=turn, model="hyai/auto")
        return (result or {}).get("request", {}).get("extra_body", {}).get("hyai", {}).get("task")

    def test_A5_scoped_key_wins_over_launch_environment(self):
        with self.profile("alpha"):
            hint = self.classify_turn("one")
        self.assertEqual((self.requests, hint), ([("one", "alpha")], "code"))

    def test_A5_overlapping_profiles_use_only_their_own_keys(self):
        self.multiplexed = True
        overlap = threading.Barrier(2, timeout=2)
        passed_gate = []

        def lookup_gate():
            overlap.wait()
            passed_gate.append(threading.current_thread())

        self.lookup_gate = lookup_gate

        def classify(profile, turn):
            with self.profile(profile):
                return self.classify_turn(turn)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(classify, "alpha", "one"), pool.submit(classify, "beta", "two")]
            hints = [future.result(timeout=7) for future in futures]
        self.assertEqual(len(set(passed_gate)), 2, "both lookups must cross the overlap barrier")
        self.assertEqual(
            (sorted(self.requests), hints), ([("one", "alpha"), ("two", "beta")], ["code", "legal"])
        )

    def test_A5_single_profile_environment_works_with_and_without_scoped_api(self):
        with self.subTest(host="scoped API, single profile"):
            self.assertEqual(self.classify_turn("one"), "reason")
            self.assertEqual(self.requests, [("one", "launch")])
        with self.subTest(host="legacy host, no scoped API"), _no_scope():
            self.assertEqual(self.classify_turn("two"), "reason")
            self.assertEqual(self.requests, [("one", "launch"), ("two", "launch")])

    def test_A7_missing_or_refused_scope_sends_nothing_and_falls_back_without_backoff(self):
        # The fake host's unbound branch can return the launch key. Neither an explicit
        # missing key nor an explicit refusal may silently become that unbound lookup.
        for label, state, turn in (("missing", None, "one"), ("refused", REFUSED, "two")):
            with self.subTest(scope=label):
                self.requests.clear()
                with self.profile(state):
                    hint = self.classify_turn(turn)
                self.assertEqual((self.requests, hint, self.mod._backoff_until), ([], "chat", 0))

    def test_A5_lookup_and_transport_errors_do_not_log_credentials_or_prompts(self):
        self.multiplexed = True
        with self.assertLogs(level="DEBUG") as logs, self.profile(REFUSED):
            self.assertEqual(self.classify_turn("one"), "chat")
        self.assertEqual(self.requests, [])
        self.assert_logs_omit_fixture_data(logs.output)

        self.multiplexed = False
        self.transport_error = OSError(" ".join((*KEYS.values(), *PROMPTS.values())))
        with self.assertLogs(level="DEBUG") as logs, self.profile("alpha"):
            self.assertEqual(self.classify_turn("two"), "chat")
        self.assertEqual(len(self.requests), 1, "must reach the failing transport")
        self.assert_logs_omit_fixture_data(logs.output)

    def assert_logs_omit_fixture_data(self, records):
        self.assertTrue(
            all(value not in record for record in records for value in (*KEYS.values(), *PROMPTS.values())),
            "logs disclosed synthetic fixture data",
        )

    def test_A8_worker_outliving_the_turn_keeps_origin_scope_and_cannot_replace_fallback(self):
        started = threading.Event()
        release = threading.Event()
        workers = []

        def delay_first_lookup():
            if started.is_set():
                return
            workers.append(threading.current_thread())
            started.set()
            if not release.wait(7):
                raise TimeoutError

        self.lookup_gate = delay_first_lookup
        self.ctx.set_config("hyai_auto", {"timeout_ms": 400})
        try:
            with self.profile("alpha"):
                first_hint = self.classify_turn("one")
            self.assertTrue(started.is_set(), "the first lookup must start before the caller times out")
            self.assertIsNot(workers[0], threading.current_thread())
            self.assertTrue(workers[0].is_alive(), "the caller must return while its worker is blocked")
            self.assertEqual((first_hint, self.requests), ("chat", []))
            self.ctx.set_config("hyai_auto", {"timeout_ms": 5000})
            with self.profile("beta"):
                second_hint = self.classify_turn("two")
                self.assertEqual(
                    len(self.requests), 1, "the next turn must run before releasing the old worker"
                )
                release.set()
                workers[0].join(3)
        finally:
            release.set()
            for worker in workers:
                if worker is not threading.current_thread():
                    worker.join(3)
        self.assertFalse(workers[0].is_alive(), "the late worker must finish before checking both turns")
        self.assertEqual(self.task_hint("one"), "chat")
        self.assertEqual(
            (self.requests, second_hint, self.task_hint("two")),
            ([("two", "beta"), ("one", "alpha")], "legal", "legal"),
        )
