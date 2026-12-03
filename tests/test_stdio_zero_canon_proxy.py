"""Isolated Zero-Canon native context and tool isolation regressions."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, dataclass, field, replace
from pathlib import Path
import stat

import pytest

from core import claude_system_prompt as csp
from core.backend_adapter import TurnContext
from core.native_turn_context import NativeTurnPayload, native_payload_scope
from core.stdio_resident.bridge_proxy_payload import (
    build_bridge_proxy_body,
    build_toolless_zc_proxy_options as _build_toolless_zc_proxy_options,
)


@dataclass(frozen=True)
class ExtendedNativePayload(NativeTurnPayload):
    extra_body: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class NativeContext(TurnContext):
    native_payload: NativeTurnPayload | None = None


def _payload() -> ExtendedNativePayload:
    return ExtendedNativePayload(
        messages=(
            {"role": "system", "content": "System\n  unchanged"},
            {"role": "developer", "content": "Developer instructions"},
            {"role": "user", "content": "Question"},
            {"role": "assistant", "content": "Earlier answer"},
        ),
        tools=({"type": "function", "function": {"name": "forbidden"}},),
        tool_choice={"type": "function", "function": {"name": "forbidden"}},
        prompt_cache_key="native-cache",
        stream_options={"include_usage": True},
        extra_body={"session_id": "resident-secret", "resume": True,
                    "fork_session": "resident-secret"},
    )


def _ctx() -> TurnContext:
    return TurnContext(model="test-model", effort="high", prompt="fallback")


async def test_non_zero_canon_profile_has_no_proxy_options() -> None:
    with native_payload_scope(_payload()):
        assert _build_toolless_zc_proxy_options(_ctx(), "standard") is None


async def test_absent_native_payload_stays_none() -> None:
    with native_payload_scope(None):
        opts = _build_toolless_zc_proxy_options(_ctx(), "zero-canon")
    assert opts is not None
    assert opts.native_payload is None
    assert build_bridge_proxy_body("m", "fallback", opts)["messages"] == [
        {"role": "user", "content": "fallback"}
    ]


@pytest.mark.parametrize("source", ["scope", "context"])
async def test_native_messages_survive_without_tools_or_sessions(source: str) -> None:
    original = _payload()
    ctx = _ctx()
    if source == "context":
        ctx = NativeContext(model="test-model", effort="high", prompt="fallback",
                            native_payload=original)
    scoped = original if source == "scope" else NativeTurnPayload()
    with native_payload_scope(scoped):
        opts = _build_toolless_zc_proxy_options(ctx, "zero-canon")
    assert opts is not None
    native = opts.native_payload
    assert native is not None
    assert native.messages == original.messages
    assert native.tools == ()
    assert native.tool_choice is None
    assert not getattr(native, "extra_body", {})
    assert native.prompt_cache_key == "native-cache"
    assert native.stream_options == {"include_usage": True}
    body = build_bridge_proxy_body("m", "flattened fallback", opts)
    assert body["messages"] == list(original.messages)
    assert not {"tools", "tool_choice", "session_id", "resume", "fork_session"} & body.keys()
    assert "resident-secret" not in repr(body)
    native.messages[0]["content"] = "changed copy"
    assert original.messages[0]["content"] == "System\n  unchanged"
    assert original.tools[0]["function"] == {"name": "forbidden"}
    assert original.extra_body["session_id"] == "resident-secret"


@pytest.mark.parametrize("ephemeral, expected_chat", [(True, None), (False, "chat-1")])
@pytest.mark.parametrize("effort, expected_effort", [("default", None), ("high", "high")])
async def test_chat_cache_and_effort_behavior(
    ephemeral: bool, expected_chat: str | None,
    effort: str, expected_effort: str | None,
) -> None:
    ctx = replace(_ctx(), conversation_ephemeral=ephemeral,
                  conversation_id=" chat-1 ", cache_key=" cache-1 ", effort=effort)
    with native_payload_scope(None):
        opts = _build_toolless_zc_proxy_options(ctx, "zero-canon")
    assert opts is not None
    assert opts.chat_id == expected_chat
    assert opts.prompt_cache_key == "cache-1"
    assert opts.reasoning_effort == expected_effort


def test_attach_p12_resident_cancel_optional_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from types import SimpleNamespace
    from adapters.stdio_resident_delta import _attach_p12_resident_cancel
    from core import p12_hub_cancel_seam

    monkeypatch.setattr(p12_hub_cancel_seam, "get_hub_p12_seam", lambda: SimpleNamespace(resident_wiring_enabled=lambda: True))
    req_empty: dict[str, object] = {}
    _attach_p12_resident_cancel(req_empty, _ctx())
    assert "_cancel_event" not in req_empty and "turn_context" not in req_empty
    ev = threading.Event()
    reg = lambda _pgid: None  # noqa: E731
    req_full: dict[str, object] = {}
    _attach_p12_resident_cancel(req_full, replace(_ctx(), cancel_event=ev, register_pgid=reg))
    assert req_full["_cancel_event"] is ev
    assert req_full["turn_context"] == {"_register_pgid": reg}


def test_stage_permissions_nul_strip_and_cleanup(tmp_path: Path) -> None:
    staged = csp.stage_system_prompt_file("a\x00b" + "é", base_dir=tmp_path)
    assert staged.file_path.name == csp.SYSTEM_PROMPT_FILENAME
    assert stat.S_IMODE(staged.dir_path.stat().st_mode) == 0o700
    assert stat.S_IMODE(staged.file_path.stat().st_mode) == 0o600
    assert staged.file_path.read_bytes() == "abé".encode() and staged.byte_len == 4
    csp.cleanup_system_prompt_dir(staged)
    csp.cleanup_system_prompt_dir(staged)
    csp.cleanup_system_prompt_dir(None)
    assert not staged.dir_path.exists()


def test_stage_cleans_dir_on_base_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(csp.os, "fchmod", lambda _fd, _mode: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        csp.stage_system_prompt_file("x", base_dir=tmp_path)
    assert list(tmp_path.glob("claude-sysprompt-*")) == []


def test_claude_p_server_loc_budget() -> None:
    root = Path(__file__).resolve().parent.parent
    assert len((root / "bridges/claude-p-bridge/server.py").read_text().splitlines()) <= 1005


def test_system_prompt_dataclasses_frozen_and_slotted(tmp_path: Path) -> None:
    for obj in (
        csp.ExtractedSystemPrefix("s", [], 1),
        csp.SystemPromptSplit(True, "s", []),
        csp.StagedSystemPrompt(tmp_path, tmp_path / "f", 1, 1),
    ):
        assert not hasattr(obj, "__dict__")
        with pytest.raises(FrozenInstanceError):
            setattr(obj, next(iter(obj.__slots__)), None)


def test_keepalive_returns_false_when_wfile_missing() -> None:
    from types import SimpleNamespace
    from adapters.stdio_resident_delta import _build_header_safe_keepalive

    hb = _build_header_safe_keepalive(SimpleNamespace(_headers_already_sent=True, wfile=None), lambda *_: True)
    assert hb is not None and hb() is False
