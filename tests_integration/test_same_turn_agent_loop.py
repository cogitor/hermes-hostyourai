"""A2/A3 and A11 scenarios through a pinned Hermes agent loop, without network I/O."""

from __future__ import annotations

import inspect
import json
import sys
import threading
import time
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

# Python -I deliberately omits the script directory. Add only this suite's own directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_loop_harness as harness  # noqa: E402
from agent_loop_harness import finish_reply, retry_reply, tool_reply  # noqa: E402

PROMPT_A = "Please write a function that sorts a list of invented numbers quickly."
PROMPT_B = "Summarise the invented meeting notes about the garden project in three lines."
OTHER_MODEL = "invented/other-model"
EXPLORATORY = "hyai-model-other-provider"


def mid_turn_edit(loop, agent, classifier, edit):
    # The first request was already built; the edit applies to the next two.
    loop.run(agent, PROMPT_A, [tool_reply(1, edit), tool_reply(2), finish_reply()])


def auto_manual_auto(loop, agent, classifier):
    loop.run(agent, PROMPT_A, [tool_reply(1, "task legal"), tool_reply(2, "task auto"), finish_reply()])


def delayed_classification(loop, agent, classifier, edit):
    # Complete the command in the classifier worker, before the result returns to the hook.
    def classify(prompt, previous, settings):
        loop.edit(edit)
        return "code"

    classifier.side_effect = classify
    loop.run(agent, PROMPT_A, [tool_reply(1), finish_reply()])
    status_unset = "not set" in loop.command("status")
    loop.run(agent, PROMPT_B, [finish_reply()], label="next-message")
    return {"status_unset": status_unset}


def retry(loop, agent, classifier, edit=None):
    loop.run(agent, PROMPT_A, [retry_reply(edit), finish_reply()])


def session_change(loop, agent, classifier):
    def new_session(agent):
        agent.session_id = "invented-compressed-session"
        loop.edit("policy quality")

    # Simulate the identity change, not compression itself. Three unknown-tool rounds
    # would end the turn early; let the real loop consume two and then finish normally.
    loop.run(agent, PROMPT_A, [tool_reply(1, new_session), tool_reply(2, "off"), finish_reply()])


def failed_read(loop, agent, classifier):
    real_get = type(loop.ctx).get_config

    def flaky_get(self, key, *args, **kwargs):
        if any(frame.function == "_on_llm_request" for frame in inspect.stack()[1:4]):
            raise OSError("invented unreadable config")
        return real_get(self, key, *args, **kwargs)

    with patch.object(type(loop.ctx), "get_config", flaky_get):
        loop.run(agent, PROMPT_A, [tool_reply(1), finish_reply()])


def corrupt_config(loop, agent, classifier):
    def corrupt(_agent):
        loop.ctx.set_config(loop.plugin.CONFIG_KEY, "invented-garbage")

    loop.run(agent, PROMPT_A, [tool_reply(1, corrupt), finish_reply()])


def overlap(loop, agent, classifier):
    other = loop.make_agent()
    failures = []

    def run_b():
        try:
            loop.run(other, PROMPT_B, [tool_reply(1), finish_reply()], label="B")
        except BaseException as exc:
            failures.append(exc)

    def start_b(_agent):
        thread = threading.Thread(target=run_b, daemon=True)
        thread.start()
        thread.join(60)
        harness.require(not thread.is_alive(), "turn B did not finish")
        if failures:
            raise harness.HarnessError("turn B failed") from failures[0]

    loop.run(agent, PROMPT_A, [tool_reply(1, start_b), finish_reply()], label="A")


def openrouter_turn(loop, agent, classifier, model, label):
    # These are the host's own fresh on-disk catalog caches, not a DNS/HTTP allowlist or
    # replacement for the request builder. The classifier and other plugin code still
    # have no access to a network, including to this provider.
    cache = loop.home / "cache" / "openrouter_model_metadata.json"
    cache.parent.mkdir(exist_ok=True)
    metadata = {"context_length": 128000, "max_completion_tokens": 4096, "pricing": {}}
    cache.write_text(json.dumps({model: metadata}), encoding="utf-8")
    caps = {"ts": time.time(), "caps": {model: {"supports_reasoning": False}}}
    (cache.parent / "reasoning_caps.json").write_text(
        json.dumps({"https://openrouter.ai/api/v1/models": caps}), encoding="utf-8"
    )
    other = loop.make_agent(provider="openrouter", model=model, base_url="https://openrouter.ai/api/v1")
    loop.run(other, PROMPT_A, [tool_reply(1), finish_reply()], label=label)


SCENARIOS = {
    "edit:policy cost": partial(mid_turn_edit, edit="policy cost"),
    "edit:off": partial(mid_turn_edit, edit="off"),
    "edit:clear": partial(mid_turn_edit, edit="clear"),
    "edit:task reason": partial(mid_turn_edit, edit="task reason"),
    "edit:policy quality": partial(mid_turn_edit, edit="policy quality"),
    "auto-manual-auto": auto_manual_auto,
    "delayed:off": partial(delayed_classification, edit="off"),
    "delayed:task rag": partial(delayed_classification, edit="task rag"),
    "retry:": retry,
    "retry:off": partial(retry, edit="off"),
    "compression": session_change,
    "failed-read": failed_read,
    "corrupt-config": corrupt_config,
    "overlap": overlap,
    "unrelated-model": partial(openrouter_turn, model=OTHER_MODEL, label="unrelated"),
}

REQUIRED = {
    "test_control_cached_task_on_every_call_of_the_turn": ("edit:policy cost",),
    "test_control_retry_without_edit_resends_cached_task": ("retry:",),
    "test_A2_loop_off_mid_turn": ("edit:off", "edit:clear"),
    "test_A2_loop_manual_task_mid_turn": ("edit:task reason",),
    "test_A2_loop_policy_edit_mid_turn": ("edit:policy quality",),
    "test_A2_loop_auto_manual_auto": ("auto-manual-auto",),
    "test_A3_classification_finishing_after_off": ("delayed:off",),
    "test_A3_classification_finishing_after_manual_pin": ("delayed:task rag",),
    "test_A2_retry_after_off_drops_hints": ("retry:off",),
    "test_A3_session_change_keeps_turn_result_and_later_edits_apply": ("compression",),
    "test_A2_failed_middleware_read_leaves_provider_request": ("failed-read",),
    "test_A2_corrupt_saved_setting_sends_no_hint": ("corrupt-config",),
    "test_A3_overlapping_turns_keep_their_own_results": ("overlap",),
    "test_A11_unrelated_model_gets_nothing": ("unrelated-model",),
}


def exercise(loop, action):
    loop.command("policy cost")
    loop.command("task auto")

    def classify(prompt, previous, settings):
        return "legal" if "meeting" in prompt else "code"

    # Keep the real hook, timing worker, provider, and middleware. Stub only the
    # classifier's inference function; prevent retry backoff from slowing the suite.
    with patch.object(loop.plugin, "_classify", side_effect=classify) as classifier, patch("time.sleep"):
        extra = action(loop, loop.make_agent(), classifier) or {}
    return {"classify_calls": classifier.call_count, **extra}


class SameTurnAgentLoop(unittest.TestCase):
    probes: harness.ProbeRunner

    def wires(self, observed, label=None):
        """Hints in the configured channel; the opposite channel must be empty."""
        out = []
        for req in observed["requests"]:
            if label and req["agent"] != label:
                continue
            if observed["transport"] == "headers":
                self.assertEqual(req["body"], {}, "body hints in headers mode")
                out.append({k.removeprefix("X-HYAI-").lower(): v for k, v in req["headers"].items()})
            else:
                self.assertEqual(req["headers"], {}, "header hints in body mode")
                out.append(req["body"])
        return out

    def each_format(self, scenario, check):
        for transport in harness.FORMATS:
            with self.subTest(case=(scenario, transport)):
                check(self.probes.probe(scenario, transport))

    # --- positive controls -------------------------------------------------

    def test_control_cached_task_on_every_call_of_the_turn(self):
        """A2/A3 control: a harmless edit (repeat policy) keeps the classified task on all calls."""

        def check(obs):
            self.assertEqual(self.wires(obs), [{"task": "code", "policy": "cost"}] * 3)
            self.assertEqual(obs["classify_calls"], 1)

        self.each_format("edit:policy cost", check)

    def test_control_retry_without_edit_resends_cached_task(self):
        """A3 control: a host retry reuses the classification without reclassifying."""

        def check(obs):
            self.assertEqual(self.wires(obs), [{"task": "code", "policy": "cost"}] * 2)
            self.assertEqual(obs["classify_calls"], 1)

        self.each_format("retry:", check)

    # --- A2 same-turn settings changes through the real loop ---------------

    def test_A2_loop_off_mid_turn(self):
        """A2: /hyai off or clear suppresses both hints on later calls only."""

        def check(obs):
            self.assertEqual(self.wires(obs), [{"task": "code", "policy": "cost"}, {}, {}])
            self.assertEqual(obs["classify_calls"], 1)
            self.assertTrue(obs["replies"][0]["cleared"])

        for edit in ("off", "clear"):
            self.each_format(f"edit:{edit}", check)

    def test_A2_loop_manual_task_mid_turn(self):
        """A2: a manual task wins over the cached classification for the rest of the turn."""

        def check(obs):
            self.assertEqual(
                self.wires(obs),
                [{"task": "code", "policy": "cost"}] + [{"task": "reason", "policy": "cost"}] * 2,
            )
            self.assertEqual(obs["classify_calls"], 1)

        self.each_format("edit:task reason", check)

    def test_A2_loop_policy_edit_mid_turn(self):
        """A2: a policy-only edit keeps the cached task and sends the new policy."""

        def check(obs):
            self.assertEqual(
                self.wires(obs),
                [{"task": "code", "policy": "cost"}] + [{"task": "code", "policy": "quality"}] * 2,
            )
            self.assertEqual(obs["classify_calls"], 1)

        self.each_format("edit:policy quality", check)

    def test_A2_loop_auto_manual_auto(self):
        """A2/A3: auto -> manual -> auto inside a turn reuses its cached result only in auto."""

        def check(obs):
            self.assertEqual(
                self.wires(obs),
                [
                    {"task": "code", "policy": "cost"},
                    {"task": "legal", "policy": "cost"},
                    {"task": "code", "policy": "cost"},
                ],
            )
            self.assertEqual(obs["classify_calls"], 1)

        self.each_format("auto-manual-auto", check)

    def test_A3_classification_finishing_after_off(self):
        """A3: a result that completes after /hyai off is not sent; the next message is not classified."""

        def check(obs):
            self.assertEqual(self.wires(obs), [{}, {}, {}])
            self.assertEqual(obs["classify_calls"], 1)
            self.assertTrue(obs["status_unset"])

        self.each_format("delayed:off", check)

    def test_A3_classification_finishing_after_manual_pin(self):
        """A3: a result that completes after a manual pin does not override the pin."""

        def check(obs):
            self.assertEqual(self.wires(obs), [{"task": "rag", "policy": "cost"}] * 3)
            self.assertEqual(obs["classify_calls"], 1)

        self.each_format("delayed:task rag", check)

    def test_A2_retry_after_off_drops_hints(self):
        """A2: after off, the rebuilt request has no hints; the failed attempt keeps its own."""

        def check(obs):
            self.assertEqual(self.wires(obs), [{"task": "code", "policy": "cost"}, {}])
            self.assertEqual(obs["classify_calls"], 1)

        self.each_format("retry:off", check)

    def test_A3_session_change_keeps_turn_result_and_later_edits_apply(self):
        """A3: a new session id in the same turn keeps the cached task; later edits still apply."""

        def check(obs):
            reqs = obs["requests"]
            self.assertNotEqual(reqs[0]["session"], reqs[1]["session"])
            self.assertEqual(
                self.wires(obs),
                [
                    {"task": "code", "policy": "cost"},
                    {"task": "code", "policy": "quality"},
                    {},
                ],
            )
            self.assertEqual(obs["classify_calls"], 1)

        self.each_format("compression", check)

    def test_A2_failed_middleware_read_leaves_provider_request(self):
        """A2: if the middleware cannot read settings, the provider-built request goes out unchanged."""

        def check(obs):
            self.assertEqual(self.wires(obs), [{"policy": "cost"}] * 2)

        self.each_format("failed-read", check)

    def test_A2_corrupt_saved_setting_sends_no_hint(self):
        """A2: a saved setting that is not a mapping is not auto; no cached task is sent."""

        def check(obs):
            self.assertEqual(self.wires(obs), [{"task": "code", "policy": "cost"}, {}])

        self.each_format("corrupt-config", check)

    def test_A3_overlapping_turns_keep_their_own_results(self):
        """A3: a second turn running in between gets its own task; the first keeps its own."""

        def check(obs):
            self.assertEqual(self.wires(obs, "B"), [{"task": "legal", "policy": "cost"}] * 2)
            self.assertEqual(self.wires(obs, "A"), [{"task": "code", "policy": "cost"}] * 2)
            self.assertEqual(obs["classify_calls"], 2)

        self.each_format("overlap", check)

    def test_A11_unrelated_model_gets_nothing(self):
        """A11/R11: another model is never classified and gets no hint."""

        def check(obs):
            self.assertEqual(self.wires(obs), [{}, {}])
            self.assertEqual(obs["classify_calls"], 0)

        self.each_format("unrelated-model", check)


def main():
    if sys.argv[1:2] == ["--probe"]:
        _, _, scenario, source, transport, dispatch, parent_net = sys.argv
        if scenario == EXPLORATORY:
            action = partial(openrouter_turn, model=harness.MODEL, label="other-provider")
        else:
            action = SCENARIOS[scenario]
        return harness.run_child(
            Path(source), dispatch, transport, parent_net, scenario, partial(exercise, action=action)
        )

    parser = harness.suite_parser(__doc__)
    parser.add_argument(
        "--explore",
        choices=harness.FORMATS,
        help="only observe the same model on another provider; not the gate",
    )
    args = parser.parse_args()
    try:
        if not args.explore:
            # A2 requires both reset commands even if the scenario map, inventory,
            # and test loop are edited together. Keep these identities independent.
            expected_resets = {
                (f"edit:{alias}", fmt) for alias in ("off", "clear") for fmt in ("body", "headers")
            }
            declared_resets = {
                (scenario, fmt)
                for scenario in REQUIRED.get("test_A2_loop_off_mid_turn", ())
                if scenario in SCENARIOS
                for fmt in harness.FORMATS
            }
            missing_resets = expected_resets - declared_resets
            harness.require(not missing_resets, f"missing required reset probes: {sorted(missing_resets)}")
        harness.require(
            set(SCENARIOS) == {s for cases in REQUIRED.values() for s in cases},
            "scenario actions do not match required inventory",
        )
        probes = harness.ProbeRunner(args.source, args.revision, args.dispatch, Path(__file__))
        if args.explore:
            print("Exploratory only (no normative assertion):")
            print(json.dumps(probes.probe(EXPLORATORY, args.explore), sort_keys=True))
            return 0
        print(f"Real Hermes loop: pinned host {args.revision}, command path={args.dispatch}", flush=True)
        return harness.run_suite(SameTurnAgentLoop, REQUIRED, probes)
    except harness.HarnessError as exc:
        print(f"Agent loop gate: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
