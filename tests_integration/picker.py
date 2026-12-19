"""Driver for the registered picker regression; only the client endpoints are scripted.

The gateway methods below run in-process. No daemon, connection, device or
agent is constructed. The test does not cover real platform or viewer rendering.
"""

import asyncio
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PRIVATE_ANSWER = "invented invalid choice"
CONTROL_NAME = "fixture-picker-control"


def probe(operation, dispatch, host_module, ctx, plugin, command):
    _, lane, field, action = operation.split(":")
    control = field == "control"
    can_ask = callable(getattr(ctx, "ask_choice", None))
    if can_ask != (dispatch == "dispatch"):
        raise AssertionError("Unexpected ask_choice capability for this pinned host")
    if dispatch == "legacy" and hasattr(ctx, "ask_choice"):
        raise AssertionError("Legacy control must have no ask_choice attribute")

    command("code cost")
    before = ctx.get_config(plugin.CONFIG_KEY)
    name = CONTROL_NAME if control else "hyai"
    args = f"pick {field}" if field != "explicit" else "policy speed"
    if field == "malformed":
        args = "pick task code"
    sibling = []
    prompts = []
    lifecycle = []
    if control:
        # Independent positive control, not a replacement for the /hyai handler.
        def host_control(_args):
            chosen = ctx.ask_choice("Fixture question", [{"value": "chosen", "label": "Shown label"}])
            return f"control={chosen}"

        ctx.register_command(CONTROL_NAME, host_control, description="Integration fixture")

    with ExitStack() as stack:
        guards = [
            stack.enter_context(
                patch.object(plugin, method, side_effect=AssertionError(f"Unexpected {method}"))
            )
            for method in ("_api_key", "_classify", "_http_get", "_report_usage")
        ]
        writes = stack.enter_context(patch.object(ctx, "set_config", wraps=ctx.set_config))
        if lane == "legacy":
            reply = command(args)
        else:
            reply = asyncio.run(
                gateway_command(host_module, lane, name, args, field, action, prompts, lifecycle, sibling)
            )
        for guard in guards:
            guard.assert_not_called()
    return {
        "reply": reply,
        "before": before,
        "after": ctx.get_config(plugin.CONFIG_KEY),
        "writes": writes.call_count,
        "prompts": prompts,
        "lifecycle": lifecycle,
        "sibling": sibling,
    }


async def gateway_command(host_module, lane, name, args, field, action, prompts, lifecycle, sibling):
    config = host_module("gateway.config", "gateway/config.py")
    session = host_module("gateway.session", "gateway/session.py")
    base = host_module("gateway.platforms.base", "gateway/platforms/base.py")
    hooks = host_module("gateway.run_inbound_hooks", "gateway/run_inbound_hooks.py")
    host_module("hermes_cli.plugin_choices", "hermes_cli/plugin_choices.py")
    host_module("gateway.plugin_command_choice", "gateway/plugin_command_choice.py")
    clarify = host_module("approval.clarify_gateway", "approval/clarify_gateway.py")

    class Runner(hooks.GatewayInboundHooksMixin):
        # Idle synthetic sessions, with no resident agent or startup side effects.
        _check_slash_access = staticmethod(lambda *_: None)
        _session_key_for_source = staticmethod(session.build_session_key)
        _session_env_scope = staticmethod(lambda _: nullcontext())
        _resident_agent_for = staticmethod(lambda _: None)
        _run_in_executor_with_context = staticmethod(asyncio.to_thread)
        _thread_metadata_for_source = staticmethod(lambda _: None)

        def _delivery_adapter_for(self, _):
            return SimpleNamespace(send_clarify=send_clarify)

    async def message(runner, source, command_name, command_args):
        event = base.MessageEvent(text=f"/{command_name} {command_args}", source=source)
        handled, output, registered = await runner._hm_dispatch_plugin_command(event, source, command_name)
        if not handled or registered != command_name or not output:
            raise AssertionError(f"Gateway did not handle registered /{command_name}")
        return output

    async def send_clarify(**request):
        prompts.append({key: request[key] for key in ("question", "choices")})
        request_id = request["clarify_id"]
        if action == "select":
            if field == "task":
                # A second real slash command changes the sibling setting before the first answers.
                other = session.SessionSource(platform=config.Platform.TELEGRAM, chat_id="other-fixture")
                sibling.append(await message(runner, other, "hyai", "policy quality"))
            answer = "SHOWN LABEL" if field == "control" else "AUTO"
            lifecycle.append("resolved" if clarify.resolve_gateway_clarify(request_id, answer) else "lost")
        elif action == "cancel":
            lifecycle.append("cancelled" if clarify.clear_session(request["session_key"]) == 1 else "lost")
        else:
            raise AssertionError(f"Unexpected messaging action: {action}")
        return base.SendResult(success=True)

    runner = Runner()
    runner.config = config.GatewayConfig()
    if lane == "chat":
        source = session.SessionSource(
            platform=config.Platform.TELEGRAM, chat_id="chat-fixture", chat_type="dm"
        )
        with patch.object(clarify, "get_clarify_timeout", return_value=0.1):
            output = await message(runner, source, name, args)
        if clarify.has_pending(runner._session_key_for_source(source)):
            raise AssertionError("Messaging clarify leaked a pending prompt")
        return output

    commands = host_module("gateway.session_commands", "gateway/session_commands.py")
    requests = host_module("gateway.session_server_requests", "gateway/session_server_requests.py")
    contract = host_module("gateway.session_contract", "gateway/session_contract.py")
    sid = "viewer-fixture"
    owner = "command-waiter-fixture"
    transport = object()

    def write(frame):
        params = frame["params"]
        if frame["method"] != "clarify" or params["session_id"] != sid or params.get("owner") != owner:
            raise AssertionError("Clarify frame was not routed to the scripted command waiter")
        (question,) = params["questions"]
        if question["multi_select"]:
            raise AssertionError("Expected a single choice")
        prompts.append({key: question[key] for key in ("question", "choices")})
        if action == "timeout":
            return  # No response; let Hermes's own timeout settle the request.
        answer = (
            PRIVATE_ANSWER if action == "invalid" else ("SHOWN LABEL" if field == "control" else "QUALITY")
        )
        if not requests.resolve(
            {"id": frame["id"], "result": {"answers": {question["qid"]: answer}, "outcome": "submitted"}},
            session_ok=lambda session_id, stream: session_id == sid and stream is events,
            transport=transport,
        ):
            raise AssertionError("Scripted viewer did not settle the actual open request")

    def publish(session_id, payload, *, event_type):
        if event_type == "request.cancel" and session_id == sid:
            lifecycle.append(payload["reason"])

    events = SimpleNamespace(
        fanout=SimpleNamespace(transports=lambda: [transport], write=write), publish=publish
    )
    local = session.SessionSource(platform=config.Platform.LOCAL, chat_id=sid)
    runner.session_store = SimpleNamespace(lookup_by_session_key=lambda _: None)
    runner.async_session_store = SimpleNamespace(lookup_by_session_key=AsyncMock(return_value=None))
    runner._adapter_for_source = lambda _: None  # no real local adapter or workspace policy
    home = str(Path.cwd())
    live = SimpleNamespace(source=local, route=runner._session_key_for_source(local), event_stream=events)
    authority = SimpleNamespace(
        profile_id=home,
        runner=runner,
        sessions={sid: live},
        authorize=Mock(),
        _require_admission_open=Mock(),
    )
    connection = SimpleNamespace(authority=authority, actor=transport)
    ref = contract.SessionRef(home, sid)
    # Admit only the synthetic local connection; leave command lookup/dispatch and clarify real.
    local_module = host_module("gateway.session_local", "gateway/session_local.py")
    with (
        patch.object(
            local_module, "authorize_local_source", side_effect=lambda r, s: r is runner and s is local
        ),
        patch.object(clarify, "get_clarify_timeout", return_value=0.1),
    ):
        if lane == "unbound":
            # command.dispatch runs the shared dispatcher, but with no attached viewer.
            with patch.object(events.fanout, "transports", return_value=[]):
                result = await commands.execute_command(
                    connection, ref, {"name": name, "arg": args}, dispatch=True
                )
        elif lane == "viewer":
            result = await commands.execute_command(
                connection, ref, {"command": f"{name} {args}", "ask_owner": owner}
            )
        else:
            raise ValueError(f"Unexpected picker lane: {lane}")
    if result.get("type") != "exec" or not result.get("output"):
        raise AssertionError(f"Gateway returned a non-exec or empty directive for /{name}")
    if requests.waiting(events, sid, "clarify"):
        raise AssertionError("Viewer clarify leaked a pending request")
    return result["output"]
