"""Worker-side A5/A7/A8 probes, invoked by the pinned real-host integration runner."""

import io
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

KEY_NAME = "HOSTYOURAI_API_KEY"
KEYS = {label: f"offline-test-value-{label}" for label in ("launch", "alpha", "beta")}
CHOICES = {"launch": "reason", "alpha": "code", "beta": "legal"}


def key_label(value):
    return next((label for label, key in KEYS.items() if key == value), "unknown")


def probe(operation, scope, ctx, plugin, invoke_hook, route, prompt):
    """Intercept only transport and observe the real scoped lookup in the worker."""
    if sys.flags.thread_inherit_context != 0:
        raise AssertionError("Scope probes require empty default thread context inheritance")
    # This is a disposable child with an allowlisted environment and synthetic home.
    if KEY_NAME in os.environ:
        raise AssertionError("Unexpected inherited classifier credential")
    os.environ[KEY_NAME] = KEYS["launch"]
    ctx.set_config(plugin.CONFIG_KEY, {"task": "auto"})
    ctx.set_config("hyai_auto", {"timeout_ms": 5000})

    @contextmanager
    def bind(label):
        mapping = {KEY_NAME: KEYS[label]} if label in KEYS else {}
        binding = scope.set_secret_scope(mapping, profile_home=str(Path.cwd() / label))
        try:
            yield
        finally:
            scope.reset_secret_scope(binding)

    requests, lookups, problems = [], [], []
    lock = threading.Lock()
    read_key = scope.get_secret
    barrier = threading.Barrier(2, timeout=3)
    release = threading.Event()
    blocked = threading.Event()
    workers = []

    def lookup(name, *args, **kwargs):
        if name != KEY_NAME:
            return read_key(name, *args, **kwargs)
        if operation == "late" and not blocked.is_set():
            workers.append(threading.current_thread())
            blocked.set()
            if not release.wait(8):
                problems.append("late lookup was not released")
        if operation == "overlap":
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                problems.append("classifier lookups did not overlap")
                raise
        try:
            value = read_key(name, *args, **kwargs)
        except scope.UnscopedSecretError:
            with lock:
                lookups.append("refused")
            raise
        with lock:
            lookups.append("missing" if value is None else key_label(value))
        return value

    def intercept(request, *, timeout):
        # Only opaque fixture labels, not headers, credentials or prompt text, leave this function.
        header = request.get_header("Authorization", "")
        identity = key_label(header.removeprefix("Bearer ")) if header.startswith("Bearer ") else "unknown"
        body = json.loads(request.data)
        turn = next(
            (label for label in ("one", "two") if body["state"]["prompt"] == f"{prompt} ({label})"),
            "unknown",
        )
        if (
            request.full_url != "https://hostyourai.com/api/decision/v1/systemone"
            or request.get_method() != "POST"
        ):
            problems.append("wrong classifier endpoint or method")
        if body.get("model") != "hyai/decider-2b":
            problems.append("wrong classifier model")
        with lock:
            requests.append([turn, identity])
        answer = {"answers": {"task": {"choice": CHOICES.get(identity, "chat"), "confidence": 0.95}}}
        return io.BytesIO(json.dumps(answer).encode())

    def hint(turn):
        routed = route({"model": "hyai/auto"}, turn)
        task = routed.get("extra_body", {}).get("hyai", {}).get("task")
        # Don't persist arbitrary candidate output in a failed assertion.
        return task if task in ("chat", *CHOICES.values()) else "unexpected-or-missing"

    def run(turn, label=None):
        with bind(label) if label is not None else nullcontext():
            if label is not None:
                value = read_key(KEY_NAME)
                if ("missing" if value is None else key_label(value)) != label:
                    raise AssertionError("Hermes did not bind the intended caller scope")
            invoke_hook(turn)
            return hint(turn)

    def late_turns():
        ctx.set_config("hyai_auto", {"timeout_ms": 500})
        try:
            first = run("one", "alpha")
            if not blocked.is_set() or workers[0] is threading.current_thread() or not workers[0].is_alive():
                raise AssertionError("First turn did not return while its classifier worker was blocked")
            if first != "chat" or requests:
                raise AssertionError("First turn did not fall back before outbound I/O")
            ctx.set_config("hyai_auto", {"timeout_ms": 5000})
            second = run("two", "beta")
            if len(requests) != 1:
                raise AssertionError("Next turn did not send once before the old worker was released")
        finally:
            release.set()
            for worker in workers:
                if worker is not threading.current_thread():
                    worker.join(3)
        if workers[0].is_alive():
            raise AssertionError("Late classifier worker failed to finish")
        return [first, second, hint("one"), hint("two")]

    scope.set_multiplex_active(operation in {"refused", "overlap"})
    try:
        # Every current pin ships the API. Mask its import for this one compatibility control.
        absent = (
            patch.dict(sys.modules, {scope.__name__: None}) if operation == "api-absent" else nullcontext()
        )
        with (
            patch.object(plugin._OPENER, "open", intercept),
            patch.object(scope, "get_secret", lookup),
            absent,
        ):
            if operation == "overlap":
                with ThreadPoolExecutor(max_workers=2) as pool:
                    one = pool.submit(run, "one", "alpha")
                    two = pool.submit(run, "two", "beta")
                    hints = [one.result(timeout=8), two.result(timeout=8)]
            elif operation == "late":
                hints = late_turns()
            elif operation in {"single", "api-absent", "scoped", "missing", "refused"}:
                hints = [run("one", {"scoped": "alpha", "missing": "missing"}.get(operation))]
            else:
                raise ValueError("Unknown scope probe")
    finally:
        scope.set_multiplex_active(False)
    if problems:
        raise AssertionError(f"Classifier harness failed: {problems}")
    return {
        "lookups": sorted(lookups),
        "requests": sorted(requests),
        "hints": hints,
        "backed_off": plugin._backoff_until != 0,
    }
