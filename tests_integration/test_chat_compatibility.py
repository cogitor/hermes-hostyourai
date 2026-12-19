r"""R16/R17: real Hermes resolution and turn loop through serialized SDK HTTP, offline.

Run from the repo with a fresh empty scratch directory and a pinned editable host:

    env -i PATH=/usr/bin:/bin HOME="$scratch" HERMES_HOME="$scratch" TMPDIR="$scratch" \
      "$venv/bin/python" -I -B tests_integration/test_chat_compatibility.py \
      --source "$checkout" --revision "$revision" --dispatch "$command_path"

Use v1.0.7 (dispatch) or v0.21.7 (legacy), as pinned in CI. This suite does not
provision anything or use live inference. Each case runs a nonstreaming turn in a
private network namespace. The HTTP fixture implements only the reported rejection,
synthetic completions and any endpoint-local model discovery during setup.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_loop_harness import (  # noqa: E402
    BASE_URL,
    FINAL_REPLY,
    MODEL,
    PROVIDER,
    ProbeRunner,
    _host_module,
    require,
    run_child,
    suite_parser,
)

CURRENT = "364f6582025d4c9c85690e1030924699f175b02d"
FLOOR = "71d34bad1045610252eda02ee79549436896e784"
PROMPT = "Which planet is known for its rings?"
CHAT_PATH = "/chat/completions"
HOSTYOURAI_POST = BASE_URL + CHAT_PATH
REJECTION = {
    "code": 3051,
    "type": "invalid_request_invalid_args",
    "message": "reasoning_effort is not enabled for this model",
}


@dataclass(frozen=True)
class Route:
    resolved: str = "custom"
    base: str = BASE_URL
    model: str = MODEL
    effort: str = "medium"
    named: bool = True
    explicit: bool = True
    override: bool = False
    model_override: str | None = None
    bare: bool = False
    # Explicit expectation when the SDK serializes a different spelling than the resolver reports.
    expected_wire_base: str | None = None

    @property
    def wire_base(self):
        return self.base if self.expected_wire_base is None else self.expected_wire_base

    @property
    def wire_model(self):
        return self.model if self.model_override is None else self.model_override


ROUTES = {
    "incident-none": Route(effort="none"),
    "incident-medium": Route(),
    "mixed-case-host": Route(base="https://HostYourAI.com/api/v1", expected_wire_base=BASE_URL),
    "override-with-hints": Route(override=True),
    "same-model-override": Route(override=True, model_override=MODEL),
    "other-model-override": Route(override=True, model_override="hyai/auto-next"),
    "other-host": Route(base="https://hostyourai.com.example.invalid/api/v1"),
    "other-path": Route(base=BASE_URL + "/other"),
    "other-model": Route(model="hyai/auto-next"),
    "native": Route(resolved=PROVIDER, named=False, explicit=False),
    "floor-named": Route(resolved=PROVIDER),
    "floor-custom": Route(named=False, bare=True),
}
CASES = {
    CURRENT: (
        "incident-none",
        "incident-medium",
        "mixed-case-host",
        "override-with-hints",
        "same-model-override",
        "other-model-override",
        "other-host",
        "other-path",
        "other-model",
        "native",
    ),
    FLOOR: ("floor-named", "floor-custom"),
}


def _seed_home(home, source, route):
    # The shared harness starts with no bundled plugins. Expose the exact pinned custom
    # profile or Hermes can silently omit the field and give a false green.
    bundled = home / "empty-bundled" / "model-providers"
    bundled.mkdir()
    (bundled / "custom").symlink_to(source / "plugins/model-providers/custom")
    config = {
        "model": {
            "provider": "custom" if route.bare else PROVIDER,
            "default": route.model,
            "context_length": 128000,
            "streaming": False,
        },
        "plugins": {"enabled": [PROVIDER]},
        "auxiliary": {"title_generation": {"enabled": False}},
    }
    if route.explicit:
        config["model"]["base_url"] = route.base
    if route.named:
        entry = {"api": route.base, "discover_models": False, "models": [route.model]}
        if route.override:
            entry["extra_body"] = {"reasoning_effort": "high", "hyai": {"policy": "quality"}}
            if route.model_override is not None:
                entry["extra_body"]["model"] = route.model_override
        config["providers"] = {PROVIDER: entry}
    (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    # Avoid unrelated model metadata fetches without mocking Hermes's cache readers.
    (home / "models_dev_cache.json").write_text('{"invented":{"models":{}}}', encoding="utf-8")
    cache = home / "cache"
    cache.mkdir()
    (cache / "openrouter_model_metadata.json").write_text(
        json.dumps({route.model: {"context_length": 128000, "max_completion_tokens": 4096, "pricing": {}}}),
        encoding="utf-8",
    )
    return config["model"]


def _wire_turn(loop, source, route, model_config):
    import httpx
    from openai import BadRequestError

    resolver = _host_module(source, "hermes_cli.runtime_provider").resolve_runtime_provider
    profiles = _host_module(source, "providers", "providers/__init__.py")
    if route.resolved == "custom":
        require(
            type(profiles.get_provider_profile("custom")).__name__ == "CustomProfile",
            "missing bundled custom profile",
        )
    if route.resolved == PROVIDER or route.override:
        if route.resolved == PROVIDER:
            loop.command("task code")
            loop.command("policy quality")
        else:
            loop.command("task auto")
    unexpected = []
    bad_requests = []
    classified = []

    def classify(*_args):
        classified.append(True)
        return "code"

    def intercept(_transport, request):
        url = str(request.url)
        if request.method == "GET" and url == route.wire_base + "/models":
            return httpx.Response(200, json={"data": [{"id": route.model, "context_length": 128000}]})
        if request.method != "POST" or url != route.wire_base + CHAT_PATH or len(loop.requests) >= 3:
            unexpected.append(True)
            return httpx.Response(400, json={"error": {"message": "Unexpected offline fixture request"}})
        body = json.loads(request.content)
        rejected = url == HOSTYOURAI_POST and body.get("model") == MODEL and "reasoning_effort" in body
        status = 400 if rejected else 200
        loop.requests.append(
            {
                "status": status,
                "url": url,
                "effort": body.get("reasoning_effort", "<absent>"),
                "hints": body.get("hyai"),
                "right_model": body.get("model") == route.wire_model,
                "prompt_intact": any(
                    m.get("role") == "user" and m.get("content") == PROMPT for m in body["messages"]
                ),
            }
        )
        if rejected:
            return httpx.Response(status, json={"error": REJECTION})
        return httpx.Response(
            status,
            json={
                "id": "invented-completion",
                "object": "chat.completion",
                "created": 1,
                "model": body.get("model"),
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": FINAL_REPLY},
                    }
                ],
            },
        )

    with (
        patch.object(httpx.HTTPTransport, "handle_request", intercept),
        patch.object(loop.tools, "get_tool_definitions", return_value=[]),
        patch.object(loop.tools, "check_toolset_requirements", return_value={}),
        patch.object(loop.plugin, "_classify", side_effect=classify),
    ):
        runtime = resolver(
            requested=model_config["provider"],
            explicit_base_url=model_config.get("base_url"),
            target_model=route.model,
            **({"explicit_api_key": "invented"} if route.bare else {}),
        )
        require(
            (runtime["provider"], runtime["base_url"], runtime["api_mode"])
            == (route.resolved, route.base, "chat_completions"),
            "unexpected resolved route",
        )
        agent = loop.agent_class(
            **{
                k: v
                for k, v in runtime.items()
                if k
                in {
                    "provider",
                    "requested_provider",
                    "base_url",
                    "api_mode",
                    "api_key",
                    "request_overrides",
                    "capabilities",
                    "credential_pool",
                }
            },
            model=route.model,
            reasoning_config={"enabled": route.effort != "none", "effort": route.effort},
            quiet_mode=True,
            skip_context_files=True,  # scan: allow (Hermes kwarg)
            skip_memory=True,
        )
        agent._cached_system_prompt = "You answer synthetic questions."
        agent._use_prompt_caching = False
        agent.compression_enabled = False
        agent.save_trajectories = False
        require(agent._disable_streaming, "expected the configured nonstreaming route")

        # Observe the SDK exception without replacing the real call, parser, or retry loop.
        original = agent._interruptible_api_call

        def observe(*args, **kwargs):
            try:
                return original(*args, **kwargs)
            except BadRequestError as exc:
                bad_requests.append(
                    exc.status_code == 400
                    and exc.code == 3051
                    and exc.type == REJECTION["type"]
                    and exc.body == REJECTION
                )
                raise

        with (
            patch.object(agent, "_interruptible_api_call", side_effect=observe),
            patch.object(agent, "_dump_api_request_debug", return_value=None),
        ):
            result = agent.run_conversation(PROMPT)

    require(not unexpected, "unexpected method, destination, or retry beyond hard fixture bound")
    require(bad_requests == [True] * sum(r["status"] == 400 for r in loop.requests), "SDK rejection mismatch")
    return {
        "completed": result.get("completed") is True and result.get("final_response") == FINAL_REPLY,
        "incident_errors": bad_requests,
        "classifications": len(classified),
    }


class ChatCompatibility(unittest.TestCase):
    def run_case(self, case):
        route = ROUTES[case]
        obs = self.probes.probe(case, "body")
        if route.override or route.resolved == PROVIDER:
            hints = {"task": "code", "policy": "quality"}
        else:
            hints = None
        target = (
            route.resolved == "custom"
            and route.wire_base == BASE_URL
            and route.model == route.wire_model == MODEL
        )
        expected_effort = "high" if route.override else route.effort
        if target or route.resolved == PROVIDER:
            expected_effort = "<absent>"
        self.assertEqual(
            (obs["requests"], obs["completed"], obs["incident_errors"], obs["classifications"]),
            (
                [
                    {
                        "status": 200,
                        "url": route.wire_base + CHAT_PATH,
                        "effort": expected_effort,
                        "hints": hints,
                        "right_model": True,
                        "prompt_intact": True,
                    }
                ],
                True,
                [],
                int(route.override),
            ),
        )


def main():
    if len(sys.argv) == 7 and sys.argv[1] == "--probe":
        _, _, case, checkout, fmt, dispatch, net = sys.argv
        source, home, route = Path(checkout), Path.cwd(), ROUTES[case]
        signal.alarm(25)
        logging.disable(logging.CRITICAL)
        if route.resolved == PROVIDER:
            os.environ["HOSTYOURAI_API_KEY"] = "invented"  # Not a usable credential.
        config = _seed_home(home, source, route)
        return run_child(
            source, dispatch, fmt, net, case, lambda loop: _wire_turn(loop, source, route, config)
        )

    args = suite_parser(__doc__).parse_args()
    require(args.revision in CASES, "expected the current or floor CI pin")
    require(args.dispatch == ("dispatch" if args.revision == CURRENT else "legacy"), "wrong dispatch for pin")
    require(Path(os.environ["TMPDIR"]).resolve() == Path.home(), "parent HOME and TMPDIR must be disposable")
    ChatCompatibility.probes = ProbeRunner(args.source, args.revision, args.dispatch, Path(__file__))
    cases = CASES[args.revision]
    suite = unittest.TestSuite()
    for case in cases:

        def test(self, case=case):
            self.run_case(case)

        name = "test_" + case.replace("-", "_")
        setattr(ChatCompatibility, name, test)
        suite.addTest(ChatCompatibility(name))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    print(
        f"cases={result.testsRun}/{len(cases)} failures={len(result.failures)} errors={len(result.errors)} skips={len(result.skipped)}"
    )
    require(result.testsRun == len(cases) and not result.skipped, "incomplete wire test inventory")
    return int(not result.wasSuccessful())


if __name__ == "__main__":
    raise SystemExit(main())
