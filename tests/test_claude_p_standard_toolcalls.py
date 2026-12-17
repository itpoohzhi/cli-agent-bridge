"""Red repro: claude-p slot affinity, per-turn argv, toolless ZC proxy."""

from __future__ import annotations

import contextlib
import inspect
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, cast

import pytest

import adapters.stdio_resident_delta as delta
from adapters.stdio_resident_adapter import StdioResidentAdapter
from core.backend_adapter import TurnContext
from core.resident_identity import ResidentIdentity
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.stdio_resident.types import (
    SLOT_PROFILE_DEFAULT,
    SLOT_PROFILE_EMULATE_UNSUPPRESSED,
    SLOT_PROFILE_TOOLS_SUPPRESSED,
    SlotAffinityKey,
    resolve_slot_profile,
)

_FLAG = "BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED"
_MISSING = object()
_WRAPPER = (
    "claude --print --input-format stream-json --output-format stream-json --verbose"
)


def _supported(target: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    params = inspect.signature(target).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in params}


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, _MISSING)
    return getattr(obj, name, _MISSING)


def _flag(argv: Any, name: str) -> Any:
    items = list(argv)
    if name not in items:
        return _MISSING
    idx = items.index(name) + 1
    return items[idx] if idx < len(items) else ""


def _envelope(**overrides: Any) -> Any:
    ident = {
        "principal_hash": "a" * 64, "conversation_id": "conv-1",
        "ephemeral": False, "cache_key": "k1", "turn_id": "turn-1",
        "scope": "global", "subagent_id": "", "scoped_session_id": "sess-1",
    }
    kwargs: dict[str, Any] = {
        "identity": ResidentIdentity(**_supported(ResidentIdentity, ident)),
        "backend_id": "claude-p", "model": "claude-sonnet-5-5",
        "effort": "high", "cwd_norm": "/tmp/w", "secret": b"k" * 32,
        "review_profile": "standard", "emulate_tools": False,
    }
    kwargs.update(overrides)
    return ResidentTurnEnvelope(**_supported(ResidentTurnEnvelope, kwargs))


def _adapter() -> Any:
    return StdioResidentAdapter(
        "claude-p",
        {
            "kind": "stdio_resident",
            "wrapper": _WRAPPER,
            "options": {"protocol": "claude-stream-json"},
        },
    )


def _ctx(**overrides: Any) -> Any:
    headers = overrides.pop("headers", None)
    kwargs: dict[str, Any] = {
        "model": "claude-sonnet-5-5", "effort": "high", "prompt": "hi",
        "backend": "claude-p", "emulate_tools": True,
        "conversation_id": "c1", "conversation_ephemeral": True,
        "cache_key": "pk1", "cwd": "/tmp/w",
        "handler": SimpleNamespace(headers=dict(headers or {})),
    }
    kwargs.update(overrides)
    return TurnContext(**_supported(TurnContext, kwargs))


class _Sink:
    def __call__(self, *_args: Any, **_kwargs: Any) -> bool:
        return True

    write = __call__


def _argv_recorder(store: dict[str, list[str]], local: Any) -> Any:
    lock = threading.Lock()

    def _execute_turn(*args: Any, **kwargs: Any) -> Any:
        for candidate in [*args, *kwargs.values()]:
            builder = _field(candidate, "argv_builder")
            if callable(builder):
                argv = [str(item) for item in cast(list[Any], builder())]
                with lock:
                    store[str(getattr(local, "label", "unknown"))] = argv
                break
        return iter(())

    return _execute_turn


def _capture_proxy(monkeypatch: pytest.MonkeyPatch, ctx: Any) -> Any:
    seen: dict[str, Any] = {}

    def _routed(*_args: Any, **kwargs: Any) -> Any:
        seen["hit"] = True
        seen["proxy"] = kwargs.get("proxy_options")
        return SimpleNamespace(text="", usage={}, tool_calls=[], ok=True)

    monkeypatch.setattr(delta, "execute_routed_turn_result", _routed, raising=False)
    with contextlib.suppress(Exception):
        delta.execute_stdio_turn(_adapter(), "claude-stream-json", ctx, _Sink())
    assert seen.get("hit") is True, "execute_routed_turn_result was not reached"
    return seen["proxy"]


def test_resolve_slot_profile_matrix() -> None:
    assert resolve_slot_profile(False, True) == SLOT_PROFILE_DEFAULT
    assert resolve_slot_profile(True, True) == SLOT_PROFILE_TOOLS_SUPPRESSED
    assert resolve_slot_profile(True, False) == SLOT_PROFILE_EMULATE_UNSUPPRESSED


def test_slot_affinity_key_default_profile() -> None:
    fields = {
        "owner_hash": "a" * 64, "chat_key": "c1", "backend_id": "claude-p",
        "model": "claude-sonnet-5-5", "effort": "high", "cwd_norm": "/tmp/w",
    }
    key = SlotAffinityKey(**_supported(SlotAffinityKey, fields))
    assert key.slot_profile == SLOT_PROFILE_DEFAULT == "default"


def test_affinity_key_separates_suppressed_from_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    suppressed = _envelope(emulate_tools=True).affinity_key()
    plain = _envelope(
        emulate_tools=False, slot_profile=SLOT_PROFILE_DEFAULT
    ).affinity_key()
    assert _envelope(emulate_tools=False).slot_profile == SLOT_PROFILE_TOOLS_SUPPRESSED
    assert suppressed.slot_profile == SLOT_PROFILE_TOOLS_SUPPRESSED
    assert plain.slot_profile == SLOT_PROFILE_DEFAULT
    assert suppressed != plain


def test_affinity_key_emulate_unsuppressed_when_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_FLAG, "0")
    loose = _envelope(emulate_tools=True).affinity_key()
    monkeypatch.setenv(_FLAG, "1")
    tight = _envelope(emulate_tools=True).affinity_key()
    assert loose.slot_profile == SLOT_PROFILE_EMULATE_UNSUPPRESSED
    assert loose != tight


@pytest.mark.parametrize(
    ("field", "value"),
    [("effort", "medium"), ("model", "claude-haiku-5-5")],
)
def test_affinity_key_keeps_effort_and_model(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    base = _envelope(emulate_tools=True).affinity_key()
    other = _envelope(emulate_tools=True, **{field: value}).affinity_key()
    assert base != other


@pytest.mark.parametrize("emulate", [True, False])
def test_build_argv_per_turn_flags(emulate: bool) -> None:
    profile = SLOT_PROFILE_TOOLS_SUPPRESSED if emulate else SLOT_PROFILE_DEFAULT
    env = _envelope(emulate_tools=emulate, slot_profile=profile)
    argv = _adapter()._build_argv(env)
    assert _flag(argv, "--model") == "claude-sonnet-5-5"
    assert _flag(argv, "--effort") == "high"
    assert list(argv).count("--verbose") == 1
    if emulate:
        assert "--include-partial-messages" in argv
        assert _flag(argv, "--tools") == ""
    else:
        assert "--tools" not in argv


def test_argv_builder_is_thread_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    adapter = _adapter()
    opts = adapter._options
    before = dict(opts) if isinstance(opts, dict) else dict(vars(opts))
    store: dict[str, list[str]] = {}
    local = threading.local()
    recorder = _argv_recorder(store, local)
    monkeypatch.setattr(adapter._runtime, "execute_turn", recorder, raising=False)
    barrier = threading.Barrier(2, timeout=10)

    def _worker(model: str, effort: str, emulate: bool) -> None:
        local.label = model
        ctx = _ctx(model=model, effort=effort, emulate_tools=emulate)
        barrier.wait()
        with contextlib.suppress(Exception):
            delta.execute_stdio_turn(adapter, "claude-stream-json", ctx, _Sink())

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [
            pool.submit(_worker, "claude-sonnet-5-5", "high", True),
            pool.submit(_worker, "claude-haiku-5-5", "low", False),
        ]
        for job in jobs:
            job.result(timeout=20)
    assert set(store) == {"claude-sonnet-5-5", "claude-haiku-5-5"}
    sonnet, haiku = store["claude-sonnet-5-5"], store["claude-haiku-5-5"]
    assert _flag(sonnet, "--model") == "claude-sonnet-5-5"
    assert _flag(sonnet, "--effort") == "high"
    assert _flag(sonnet, "--tools") == ""
    assert _flag(haiku, "--model") == "claude-haiku-5-5"
    assert _flag(haiku, "--effort") == "low"
    assert _flag(haiku, "--tools") == ""
    assert adapter._options == before


@pytest.mark.parametrize(
    ("effort", "ephemeral", "chat", "want_effort", "want_chat"),
    [
        ("medium", True, "c1", "medium", None),
        ("default", False, "keyed-1", None, "keyed-1"),
    ],
)
def test_zero_canon_toolless_proxy_options(
    monkeypatch: pytest.MonkeyPatch, effort: str, ephemeral: bool,
    chat: str, want_effort: str | None, want_chat: str | None,
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    ctx = _ctx(
        effort=effort, conversation_ephemeral=ephemeral, conversation_id=chat,
        review_profile="zero-canon", headers={"X-Review-Profile": "Zero-Canon"},
    )
    proxy = _capture_proxy(monkeypatch, ctx)
    assert proxy is not None
    assert _field(proxy, "reasoning_effort") == want_effort
    assert _field(proxy, "chat_id") == want_chat
    assert _field(proxy, "native_payload") is None
    if ephemeral:
        assert _field(proxy, "prompt_cache_key") == "pk1"


def test_standard_profile_proxy_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    ctx = _ctx(emulate_tools=False, headers={})
    proxy = _capture_proxy(monkeypatch, ctx)
    assert proxy is None or _field(proxy, "native_payload") is None
