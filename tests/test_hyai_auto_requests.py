"""A2/A3: apply a cached classification to freshly built requests in the same turn."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from unittest import TestCase, mock

from test_hyai_router import MergingCtx, _load_module

MODEL = "hyai/auto"
TURN = "synthetic-turn"
SESSION = "synthetic-session"
COMPRESSED = "synthetic-compressed-session"
PROMPT = "Explain why the invented example uses two different colors."
FORMATS = ("body", "headers")


class AutoRequestSpec(TestCase):
    def start(self, transport):
        self.mod = _load_module()
        self.ctx = MergingCtx()
        self.ctx.set_config(self.mod.CONFIG_KEY, {"transport": transport, "policy": "cost"})
        self.mod.register(self.ctx)
        handler = self.ctx.handler
        assert handler is not None
        self.command = handler
        self.assertIn("task=auto", self.command("task auto"))
        # Stub inference only; the registered hook still chooses and caches the result.
        classifier = mock.patch.object(self.mod, "_classify_in_time", return_value="chat")
        self.classify = classifier.start()
        self.addCleanup(classifier.stop)

    def hook(self, turn_id=TURN):
        self.ctx.hooks["pre_llm_call"](
            model=MODEL,
            session_id=SESSION,
            turn_id=turn_id,
            user_message=PROMPT,
            conversation_history=[{"role": "user", "content": PROMPT}],
            platform="cli",
        )

    def build(self, *, session_id=COMPRESSED, model=MODEL):
        profile = self.mod.hostyourai
        body = profile.build_extra_body(model=model, session_id=session_id)
        extra_body, kwargs = profile.build_api_kwargs_extras(model=model, session_id=session_id)
        return {
            "model": model,
            "messages": [{"role": "system", "content": "A synthetic instruction."}],
            "tools": [{"type": "function", "function": {"name": "invented_tool"}}],
            **kwargs,
            "extra_body": {"example": {"keep": True}, **body, **extra_body},
            "extra_headers": {"X-Example": "keep", **kwargs.get("extra_headers", {})},
        }

    def route(self, request, *, session_id=COMPRESSED, turn_id=TURN):
        before = deepcopy(request)
        turn = {"turn_id": turn_id} if turn_id is not None else {}
        try:
            outcome = self.ctx.middleware["llm_request"](
                request=request,
                model=request["model"],
                provider="hostyourai",
                session_id=session_id,
                **turn,
            )
        finally:
            self.assertEqual(request, before, "middleware mutated its input")
        sent = (outcome or {}).get("request", request)
        nonrouting = {k: v for k, v in sent.items() if k not in ("extra_body", "extra_headers")}
        self.assertEqual(
            nonrouting, {k: v for k, v in before.items() if k not in ("extra_body", "extra_headers")}
        )
        return sent

    def assert_hints(self, request, transport, *, task=None, policy=None):
        hints = {key: value for key, value in (("task", task), ("policy", policy)) if value is not None}
        body = {"example": {"keep": True}}
        headers = {"X-Example": "keep"}
        if transport == "body" and hints:
            body["hyai"] = hints
        elif transport == "headers":
            headers.update({f"X-HYAI-{key.title()}": value for key, value in hints.items()})
        self.assertEqual((request["extra_body"], request["extra_headers"]), (body, headers))

    def prime(self, transport):
        self.start(transport)
        self.hook()
        request = self.build(session_id=SESSION)
        self.assert_hints(request, transport, policy="cost")
        sent = self.route(request, session_id=SESSION)
        self.assert_hints(sent, transport, task="chat", policy="cost")
        self.classify.assert_called_once()
        return sent

    def test_A2_reset_stops_the_cached_task_on_the_next_request(self):
        for transport in FORMATS:
            for command in ("off", "clear"):
                with self.subTest(transport=transport, command=command):
                    sent = self.prime(transport)
                    self.assertIn("cleared", self.command(command))
                    self.assertIn("not set", self.command("status"))
                    request = self.build()
                    self.assert_hints(request, transport)
                    later = self.route(request)
                    self.classify.assert_called_once()
                    self.assert_hints(sent, transport, task="chat", policy="cost")
                    self.assert_hints(later, transport)

    def test_A2_manual_code_wins_over_cached_chat(self):
        for transport in FORMATS:
            with self.subTest(transport=transport):
                sent = self.prime(transport)
                self.assertIn("task=code", self.command("task code"))
                request = self.build()
                self.assert_hints(request, transport, task="code", policy="cost")
                later = self.route(request)
                self.classify.assert_called_once()
                self.assert_hints(sent, transport, task="chat", policy="cost")
                self.assert_hints(later, transport, task="code", policy="cost")

    def test_A2_policy_edit_keeps_the_classification(self):
        for transport in FORMATS:
            with self.subTest(transport=transport):
                sent = self.prime(transport)
                self.assertIn("policy=quality", self.command("policy quality"))
                request = self.build()
                self.assert_hints(request, transport, policy="quality")
                self.assert_hints(self.route(request), transport, task="chat", policy="quality")
                self.assert_hints(sent, transport, task="chat", policy="cost")
                self.classify.assert_called_once()

    def test_A2_failed_settings_read_leaves_provider_request_unchanged(self):
        for transport in FORMATS:
            with self.subTest(transport=transport):
                self.prime(transport)
                request = self.build()
                self.assert_hints(request, transport, policy="cost")
                # The provider already built a request; only the middleware read now fails.
                with mock.patch.object(self.ctx, "get_config", side_effect=OSError("synthetic read error")):
                    later = self.route(request)
                self.assertEqual(later, request)
                self.classify.assert_called_once()

    def test_A3_unchanged_auto_reuses_one_classification_across_compression(self):
        for transport in FORMATS:
            with self.subTest(transport=transport):
                self.prime(transport)
                for _ in range(2):
                    self.assert_hints(self.route(self.build()), transport, task="chat", policy="cost")
                self.classify.assert_called_once()

    def test_A3_cached_task_is_not_used_for_another_turn_missing_id_or_near_miss_model(self):
        other_turn = "synthetic-other-turn"
        for transport in FORMATS:
            with self.subTest(transport=transport):
                self.prime(transport)
                for turn_id, model, policy in (
                    (other_turn, MODEL, "cost"),
                    (None, MODEL, "cost"),
                    ("", MODEL, "cost"),
                    (TURN, "hyai/auto-2", None),
                ):
                    with self.subTest(turn_id=turn_id, model=model):
                        self.assert_hints(
                            self.route(self.build(model=model), turn_id=turn_id), transport, policy=policy
                        )
                self.classify.assert_called_once()
                self.classify.return_value = "legal"
                self.hook(turn_id=other_turn)
                self.assert_hints(
                    self.route(self.build(), turn_id=other_turn), transport, task="legal", policy="cost"
                )
                self.assert_hints(self.route(self.build()), transport, task="chat", policy="cost")
                self.assertEqual(self.classify.call_count, 2)

    def test_A3_classification_finishing_after_off_cannot_restore_a_hint(self):
        for transport in FORMATS:
            with self.subTest(transport=transport):
                self.start(transport)
                started, release, completed = Event(), Event(), Event()

                def classify(*args, started=started, release=release, completed=completed):
                    started.set()
                    if not release.wait(timeout=10):
                        raise TimeoutError("test did not release the classifier")
                    completed.set()
                    return "chat"

                self.classify.side_effect = classify
                with ThreadPoolExecutor(max_workers=1) as pool:
                    hook = pool.submit(self.hook)
                    try:
                        self.assertTrue(started.wait(timeout=5), "classifier did not start")
                        self.assertIn("cleared", self.command("off"))
                        self.assertIn("not set", self.command("status"))
                        self.assertFalse(completed.is_set())
                    finally:
                        release.set()
                    hook.result(timeout=5)
                self.assertTrue(completed.is_set(), "classification did not finish normally")
                request = self.build()
                self.assert_hints(request, transport)
                later = self.route(request)
                self.classify.assert_called_once()
                self.assert_hints(later, transport)
