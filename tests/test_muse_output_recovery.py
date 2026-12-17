"""Focused scripted tests for Muse 64 KiB output recovery, replay buffering, and HOME/XDG isolation."""

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

from __future__ import annotations

import collections
import hashlib
import json
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.stdio_drivers.muse_driver import _MUSE_SERVE_ARGS, MuseMspDriver
from adapters.stdio_drivers.muse_env import build_muse_env, build_muse_zero_canon_env
from adapters.stdio_drivers.muse_output_recovery import (
    build_item_read_output_msg,
    extract_recovered_suffix,
    missing_output_suffix,
    parse_item_read_output_page,
)
from adapters.stdio_drivers.muse_session_lifecycle import MuseRetainingDriver
from adapters.stdio_drivers.muse_session_start import SUPPORTED_MUSE_SERVE_FLAGS
from core.session_plane import zc_env_guard
from core.stdio_resident import runtime_wire
from core.stdio_resident.mcp_capture_server import (
    TurnMcpSessionSpec,
    TurnWireSessionScope,
)
from core.stdio_resident.process_io import LINE, TIMEOUT, TaggedLine
from core.stdio_resident.resident_poll_slice import PollSliceOptions
from core.stdio_resident.runtime_types import ResidentStreamError
from core.stdio_resident.zero_canon_router import (
    ZeroCanonIsolation,
    zero_canon_isolation,
)
from core.zero_canon_persisted_home import build_persisted_zc_env

_XDG_AND_TMP_KEYS: tuple[str, ...] = (
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "TMPDIR",
)


def _rpc(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _item_delta(sid: str, item_id: str, delta: str, *, field: str = "text") -> str:
    return _rpc(
        {
            "jsonrpc": "2.0",
            "method": "item/delta",
            "params": {
                "sessionId": sid,
                "itemId": item_id,
                "field": field,
                "delta": delta,
            },
        }
    )


def _item_completed(
    sid: str,
    item_id: str,
    text: str,
    *,
    truncated: bool = True,
    output_ref: dict[str, Any] | None = None,
    kind: str | None = "assistantMessage",
    kind_field: str = "kind",
    message_phase: str | None = None,
) -> str:
    item: dict[str, Any] = {
        "itemId": item_id,
        "text": text,
        "truncated": truncated,
    }
    if kind is not None:
        item[kind_field] = kind
    if output_ref is not None:
        item["outputRef"] = output_ref
    if message_phase is not None:
        item["messagePhase"] = message_phase
    return _rpc(
        {
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {"sessionId": sid, "item": item},
        }
    )


def _turn_completed(sid: str) -> str:
    return _rpc(
        {"jsonrpc": "2.0", "method": "turn/completed", "params": {"sessionId": sid}}
    )


def _read_output_response(
    req_id: int,
    content: str,
    offset_bytes: int,
    *,
    eof: bool,
    byte_len: int | None = None,
    encoding: str = "utf8",
    media_type: str = "text/plain",
) -> str:
    actual_len = len(content.encode("utf-8")) if byte_len is None else byte_len
    return _rpc(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": content,
                "offsetBytes": offset_bytes,
                "byteLen": actual_len,
                "eof": eof,
                "encoding": encoding,
                "mediaType": media_type,
            },
        }
    )


class _ScriptedMuseHandle:
    """In-memory scripted handle mimicking ResidentProcessHandle outcome semantics."""

    generation: int = 1
    ephemeral: bool = False
    slot_id: str = "slot-recovery"
    pid: int = 42424

    def __init__(
        self,
        initial_lines: list[str] | None = None,
        *,
        on_read_output: Callable[[dict[str, Any]], list[str]] | None = None,
        timeout_when_empty: bool = False,
        ack_leave: bool = True,
    ) -> None:
        self.sent: list[dict[str, Any]] = []
        self._queue: collections.deque[TaggedLine] = collections.deque(
            TaggedLine(line=line, generation=self.generation, pid=self.pid)
            for line in (initial_lines or [])
        )
        self._on_read_output: Callable[[dict[str, Any]], list[str]] | None = (
            on_read_output
        )
        self._timeout_when_empty: bool = timeout_when_empty
        self._ack_leave: bool = ack_leave

    def is_alive(self) -> bool:
        return True

    def enqueue(self, *lines: str) -> None:
        for line in lines:
            self._queue.append(
                TaggedLine(line=line, generation=self.generation, pid=self.pid)
            )

    def write(self, data: bytes) -> None:
        for raw in data.splitlines():
            msg = cast(dict[str, Any], json.loads(raw))
            self.sent.append(msg)
            method = msg.get("method")
            if method in {"initialize", "session/start"} or (
                method == "session/leave" and self._ack_leave
            ):
                params = cast(dict[str, Any], msg.get("params", {}))
                self.enqueue(
                    _rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {"sessionId": params.get("sessionId")},
                        }
                    )
                )
            elif method == "item/readOutput" and self._on_read_output is not None:
                params = cast(dict[str, Any], msg.get("params", {}))
                out_ref = params.get("outputRef")
                if not isinstance(out_ref, str) or not out_ref:
                    self.enqueue(
                        _rpc(
                            {
                                "jsonrpc": "2.0",
                                "id": msg["id"],
                                "error": {
                                    "code": -32602,
                                    "message": "invalid item/readOutput params: invalid type: map, expected a string",
                                },
                            }
                        )
                    )
                    continue
                produced = self._on_read_output(msg)
                if produced:
                    self.enqueue(*produced)

    def read_line_outcome(
        self, timeout_s: float | None = None
    ) -> tuple[str, TaggedLine | None]:
        del timeout_s
        if self._queue:
            return (LINE, self._queue.popleft())
        return (TIMEOUT, None) if self._timeout_when_empty else ("eof", None)

    def read_line(self, timeout_s: float | None = None) -> TaggedLine | None:
        kind, tagged = self.read_line_outcome(timeout_s)
        return tagged if kind == LINE else None


class _DummyMcpServer:
    def __init__(self) -> None:
        self.captured_event = threading.Event()
        self.cancel_wait_s = 0.05
        self.session = None


def _make_paged_responder(
    full_text: str,
    page_char_sizes: list[int] | None = None,
    *,
    pre_page_frames: dict[int, list[str]] | None = None,
) -> Any:
    full_bytes = full_text.encode("utf-8")
    pages: list[tuple[int, str, bool]] = []
    if page_char_sizes is None:
        pages.append((0, full_text, True))
    else:
        pos = 0
        byte_off = 0
        for idx, size in enumerate(page_char_sizes):
            piece = (
                full_text[pos : pos + size]
                if idx < len(page_char_sizes) - 1
                else full_text[pos:]
            )
            pos += len(piece)
            eof = pos >= len(full_text)
            pages.append((byte_off, piece, eof))
            byte_off += len(piece.encode("utf-8"))
    by_offset = {off: (piece, eof) for off, piece, eof in pages}
    assert sum(len(piece.encode("utf-8")) for _, piece, _ in pages) == len(full_bytes)
    call_idx = 0

    def responder(msg: dict[str, Any]) -> list[str]:
        nonlocal call_idx
        params = cast(dict[str, Any], msg["params"])
        off = int(params["offsetBytes"])
        piece, eof = by_offset[off]
        frames: list[str] = list((pre_page_frames or {}).get(call_idx, []))
        frames.append(_read_output_response(int(msg["id"]), piece, off, eof=eof))
        call_idx += 1
        return frames

    return responder


def _run_stream(
    driver: MuseMspDriver, handle: _ScriptedMuseHandle, mode: str
) -> list[Any]:
    if mode == "plain":
        return list(runtime_wire._stream_plain(driver, handle, {}, 5.0))
    srv = cast(Any, _DummyMcpServer())
    return list(
        runtime_wire._stream_with_mcp(
            driver, handle, {}, (5.0, PollSliceOptions()), srv
        )
    )


@pytest.mark.parametrize("mode", ["plain", "mcp"])
def test_truncated_user_message_without_output_ref_does_not_interrupt_assistant_reply(
    mode: str,
) -> None:
    sid = "s-user-prompt-overflow"
    prompt_echo = "USER_PROMPT_ECHO_" + "Q" * 128
    handle = _ScriptedMuseHandle(
        [
            _item_completed(
                sid, "i-user-prompt", prompt_echo, kind="userMessage", truncated=True
            ),
            _item_delta(sid, "i-assistant", "assistant reply"),
            _item_completed(
                sid,
                "i-assistant",
                "assistant reply",
                kind="assistantMessage",
                truncated=False,
            ),
            _turn_completed(sid),
        ]
    )

    chunks = _run_stream(MuseMspDriver(), handle, mode)

    assert "".join(c.text for c in chunks if c.text) == "assistant reply"
    assert "".join(c.reasoning for c in chunks if c.reasoning) == ""
    assert chunks[-1].is_terminal is True
    assert not any(m.get("method") == "item/readOutput" for m in handle.sent)


@pytest.mark.parametrize("kind_field", ["kind", "type"])
@pytest.mark.parametrize(
    "kind",
    [
        "userMessage",
        "commandExecution",
        "toolCall",
        "mcpToolCall",
        "fileChange",
        "  userMessage  ",
    ],
)
@pytest.mark.parametrize("with_output_ref", [False, True])
def test_truncated_non_output_items_never_trigger_output_recovery(
    kind_field: str, kind: str, with_output_ref: bool
) -> None:
    sid = "s-non-output"
    non_output_payload = "NON_ASSISTANT_PAYLOAD"
    output_ref = (
        {"id": "out-non-assistant", "byteLen": len("RECOVERED_NON_ASSISTANT")}
        if with_output_ref
        else None
    )
    handle = _ScriptedMuseHandle(
        [
            _item_completed(
                sid,
                "i-non-output",
                non_output_payload,
                truncated=True,
                output_ref=output_ref,
                kind=kind,
                kind_field=kind_field,
            ),
            _item_delta(sid, "i-assistant", "assistant reply"),
            _item_completed(
                sid,
                "i-assistant",
                "assistant reply",
                kind="assistantMessage",
                truncated=False,
            ),
            _turn_completed(sid),
        ],
        on_read_output=_make_paged_responder("RECOVERED_NON_ASSISTANT"),
    )

    chunks = _run_stream(MuseMspDriver(), handle, "plain")

    assert "".join(c.text for c in chunks if c.text) == "assistant reply"
    assert "".join(c.reasoning for c in chunks if c.reasoning) == ""
    assert all(
        non_output_payload not in c.text and non_output_payload not in c.reasoning
        for c in chunks
    )
    assert chunks[-1].is_terminal is True
    assert not any(m.get("method") == "item/readOutput" for m in handle.sent)


@pytest.mark.parametrize(
    "kind", ["assistantMessage", "agentMessage", "message", "reasoning", "thought"]
)
def test_truncated_recoverable_kind_without_output_ref_still_fails_closed(
    kind: str,
) -> None:
    sid, item_id = "s-recoverable-missing-ref", "i-recoverable"
    handle = _ScriptedMuseHandle(
        [
            _item_completed(sid, item_id, "truncated output", kind=kind),
            _turn_completed(sid),
        ]
    )

    with pytest.raises(RuntimeError, match="muse_output_recovery_missing_output_ref"):
        _ = _run_stream(MuseMspDriver(), handle, "plain")

    assert not any(m.get("method") == "item/readOutput" for m in handle.sent)


@pytest.mark.parametrize(
    ("kind", "field"),
    [
        ("assistantMessage", "text"),
        ("agentMessage", "text"),
        ("message", "text"),
        ("reasoning", "reasoning"),
        ("thought", "reasoning"),
    ],
)
def test_truncated_recoverable_kinds_still_recover_exact_output(
    kind: str, field: str
) -> None:
    sid, item_id = "s-recoverable-success", "i-recoverable"
    full_output = f"{kind}: complete output with suffix"
    streamed = full_output[:20] + "…"
    handle = _ScriptedMuseHandle(
        [
            _item_delta(sid, item_id, streamed, field=field),
            _item_completed(
                sid,
                item_id,
                streamed,
                kind=kind,
                output_ref={
                    "id": "out-recoverable",
                    "byteLen": len(full_output.encode("utf-8")),
                },
            ),
            _turn_completed(sid),
        ],
        on_read_output=_make_paged_responder(full_output),
    )

    chunks = _run_stream(MuseMspDriver(), handle, "plain")

    recovered = "".join(getattr(c, field) for c in chunks if getattr(c, field))
    other_field = "reasoning" if field == "text" else "text"
    assert recovered == full_output
    assert (
        "".join(getattr(c, other_field) for c in chunks if getattr(c, other_field))
        == ""
    )
    assert len([m for m in handle.sent if m.get("method") == "item/readOutput"]) == 1


@pytest.mark.parametrize("with_output_ref", [False, True])
def test_omitted_item_kind_keeps_existing_recovery_behavior(
    with_output_ref: bool,
) -> None:
    sid, item_id = "s-omitted-kind", "i-omitted-kind"
    full_output = "complete output without an explicit kind"
    streamed = full_output[:15] + "…"
    output_ref = (
        {"id": "out-omitted-kind", "byteLen": len(full_output.encode("utf-8"))}
        if with_output_ref
        else None
    )
    handle = _ScriptedMuseHandle(
        [
            _item_delta(sid, item_id, streamed),
            _item_completed(
                sid,
                item_id,
                streamed,
                kind=None,
                output_ref=output_ref,
            ),
            _turn_completed(sid),
        ],
        on_read_output=_make_paged_responder(full_output),
    )

    if with_output_ref:
        chunks = _run_stream(MuseMspDriver(), handle, "plain")
        assert "".join(c.text for c in chunks if c.text) == full_output
        assert (
            len([m for m in handle.sent if m.get("method") == "item/readOutput"]) == 1
        )
    else:
        with pytest.raises(
            RuntimeError, match="muse_output_recovery_missing_output_ref"
        ):
            _ = _run_stream(MuseMspDriver(), handle, "plain")
        assert not any(m.get("method") == "item/readOutput" for m in handle.sent)


def test_default_resident_args_exclude_no_session_log() -> None:
    assert "--no-session-log" not in _MUSE_SERVE_ARGS
    assert "--no-session-log" not in SUPPORTED_MUSE_SERVE_FLAGS
    driver = MuseMspDriver(
        {"technical_ref": {"binary_path": "/bin/muse", "binary_sha256": "deadbeef"}}
    )
    args = driver._cli_args()
    assert "--no-session-log" not in args
    assert SUPPORTED_MUSE_SERVE_FLAGS == {tok for tok in args if tok.startswith("--")}


def test_single_page_recovery_emits_exact_full_text_at_64kib_boundary() -> None:
    sid, item_id = "s-single", "i-single"
    boundary_head = "ROW-1093: alp"
    prefix_body = "A" * (65_533 - len(boundary_head)) + boundary_head
    tail_body = "ha..." + "B" * (30_483 - len("ha..."))
    full_text = prefix_body + tail_body
    assert len(full_text.encode("utf-8")) == 96_016
    streamed = prefix_body + "…"
    assert len(streamed.encode("utf-8")) == 65_536
    output_ref = {"id": "out-1", "byteLen": len(full_text.encode("utf-8"))}

    handle = _ScriptedMuseHandle(
        [
            _item_delta(sid, item_id, streamed[:32_000]),
            _item_delta(sid, item_id, streamed[32_000:]),
            _item_completed(
                sid, item_id, streamed, truncated=True, output_ref=output_ref
            ),
            _turn_completed(sid),
        ],
        on_read_output=_make_paged_responder(full_text),
    )
    driver = MuseMspDriver()
    chunks = list(runtime_wire._stream_plain(driver, handle, {}, 5.0))
    emitted_parts = [c.text for c in chunks if c.text]
    assert emitted_parts == [prefix_body[:32_000], prefix_body[32_000:], tail_body]
    assert "".join(emitted_parts) == full_text
    assert len("".join(emitted_parts).encode("utf-8")) == 96_016
    assert "…" not in "".join(emitted_parts)
    assert any(c.is_terminal for c in chunks)
    read_reqs = [m for m in handle.sent if m.get("method") == "item/readOutput"]
    assert len(read_reqs) == 1
    assert read_reqs[0]["params"] == {
        "sessionId": sid,
        "itemId": item_id,
        "outputRef": "out-1",
        "offsetBytes": 0,
    }


def test_build_item_read_output_msg_sends_string_id_and_rejects_invalid_output_ref() -> (
    None
):
    raw = build_item_read_output_msg(
        "s-1", "i-1", {"id": "out-1", "byteLen": 96_016}, 0, 7
    )
    assert json.loads(raw) == {
        "jsonrpc": "2.0",
        "method": "item/readOutput",
        "id": 7,
        "params": {
            "sessionId": "s-1",
            "itemId": "i-1",
            "outputRef": "out-1",
            "offsetBytes": 0,
        },
    }
    for bad_ref in (
        {},
        {"byteLen": 20},
        {"id": ""},
        {"id": None},
        {"id": 123},
        {"id": True},
        {"id": {"nested": "out-1"}},
        {"id": ["out-1"]},
    ):
        with pytest.raises(ValueError, match="outputRef"):
            _ = build_item_read_output_msg("s-1", "i-1", bad_ref, 0, 8)


def test_multipage_recovery_paginates_until_eof_with_exact_full_text() -> None:
    sid, item_id = "s-multi", "i-multi"
    full_text = "Привет " * 40 + "🚀" * 15 + " конец!"
    streamed = full_text[:60] + "…"
    output_ref = {"id": "out-multi", "byteLen": len(full_text.encode("utf-8"))}

    handle = _ScriptedMuseHandle(
        [
            _item_delta(sid, item_id, streamed),
            _item_completed(
                sid, item_id, streamed, truncated=True, output_ref=output_ref
            ),
            _turn_completed(sid),
        ],
        on_read_output=_make_paged_responder(full_text, [50, 70, 999]),
    )
    driver = MuseMspDriver()
    chunks = list(runtime_wire._stream_plain(driver, handle, {}, 5.0))
    emitted = [c.text for c in chunks if c.text]
    assert emitted == [full_text[:60], full_text[60:]]
    assert "".join(emitted) == full_text
    read_reqs = [m for m in handle.sent if m.get("method") == "item/readOutput"]
    assert len(read_reqs) == 3
    assert [m["params"]["outputRef"] for m in read_reqs] == [
        "out-multi",
        "out-multi",
        "out-multi",
    ]
    offsets = [int(m["params"]["offsetBytes"]) for m in read_reqs]
    assert offsets == [
        0,
        len(full_text[:50].encode("utf-8")),
        len(full_text[:120].encode("utf-8")),
    ]


def test_utf8_mid_codepoint_prefix_recovery_is_valid_utf8_and_lossless() -> None:
    full_text = "abc😀Привет мир"
    full_bytes = full_text.encode("utf-8")
    # Slice inside the 4-byte emoji (lead byte at 3, continuation bytes at 4, 5, 6).
    mid_prefix = full_bytes[:5]
    marker = "…".encode("utf-8")
    assert extract_recovered_suffix(full_bytes, mid_prefix) == "😀Привет мир"
    assert extract_recovered_suffix(full_bytes, mid_prefix, marker) == "😀Привет мир"
    # Clean boundary immediately after emoji emits only the remaining Cyrillic text.
    clean_prefix = "abc😀".encode("utf-8")
    assert extract_recovered_suffix(full_bytes, clean_prefix) == "Привет мир"
    assert extract_recovered_suffix(full_bytes, clean_prefix, marker) == "Привет мир"


def test_legitimate_ellipsis_preserved_and_synthetic_ellipsis_proven_or_fail_closed() -> (
    None
):
    marker = "…".encode("utf-8")
    # 1. Legitimate trailing ellipsis in full text when no delta was emitted is preserved.
    assert (
        extract_recovered_suffix("Wait for it…".encode("utf-8"), b"") == "Wait for it…"
    )
    # 2. Already-emitted legitimate ellipsis matching full text is NOT duplicated.
    assert (
        extract_recovered_suffix(
            "Hello… world…".encode("utf-8"), "Hello…".encode("utf-8")
        )
        == " world…"
    )
    # 3. Held ellipsis proven legitimate is emitted once as part of suffix.
    assert (
        extract_recovered_suffix("Hello… world…".encode("utf-8"), b"Hello", marker)
        == "… world…"
    )
    # 4. Held ellipsis proven synthetic is discarded so emitted + suffix == full text.
    assert (
        extract_recovered_suffix("Hello world".encode("utf-8"), b"Hello", marker)
        == " world"
    )
    # 5. Already-emitted ellipsis (not held) cannot be retroactively stripped; fails closed.
    with pytest.raises(RuntimeError, match="muse_output_recovery_prefix_mismatch"):
        _ = extract_recovered_suffix(
            "Hello world".encode("utf-8"), "Hello…".encode("utf-8")
        )
    # 6. Bare held synthetic marker with no proven prefix fails closed.
    with pytest.raises(RuntimeError, match="muse_output_recovery_prefix_mismatch"):
        _ = missing_output_suffix("Hello world".encode("utf-8"), b"", marker)
    # 7. Bare held legitimate marker at index 0 is preserved.
    assert (
        extract_recovered_suffix("…Hello world".encode("utf-8"), b"", marker)
        == "…Hello world"
    )
    # 8. Prefix mismatch fails closed.
    with pytest.raises(RuntimeError, match="muse_output_recovery_prefix_mismatch"):
        _ = extract_recovered_suffix(
            "Actual full output".encode("utf-8"), b"Different prefix", marker
        )


@pytest.mark.parametrize("mode", ["plain", "mcp"])
def test_stream_ellipsis_holdback_preserves_legitimate_and_strips_synthetic(
    mode: str,
) -> None:
    # A. Legitimate ellipsis at exact truncation boundary is preserved once.
    sid_a = "s-legit-boundary"
    full_a = "Hello… world…"
    handle_a = _ScriptedMuseHandle(
        [
            _item_delta(sid_a, "i-a", "Hello…"),
            _item_completed(
                sid_a,
                "i-a",
                "Hello…",
                truncated=True,
                output_ref={"id": "out-a", "byteLen": len(full_a.encode("utf-8"))},
            ),
            _turn_completed(sid_a),
        ],
        on_read_output=_make_paged_responder(full_a),
    )
    chunks_a = _run_stream(MuseMspDriver(), handle_a, mode)
    assert "".join(c.text for c in chunks_a if c.text) == full_a

    # B. Legitimate ellipsis followed by synthetic truncation ellipsis -> keeps real, drops synthetic.
    sid_b = "s-double-ellipsis"
    full_b = "Hello… world"
    handle_b = _ScriptedMuseHandle(
        [
            _item_delta(sid_b, "i-b", "Hello……"),
            _item_completed(
                sid_b,
                "i-b",
                "Hello……",
                truncated=True,
                output_ref={"id": "out-b", "byteLen": len(full_b.encode("utf-8"))},
            ),
            _turn_completed(sid_b),
        ],
        on_read_output=_make_paged_responder(full_b),
    )
    chunks_b = _run_stream(MuseMspDriver(), handle_b, mode)
    assert "".join(c.text for c in chunks_b if c.text) == full_b

    # C. Legitimate ellipsis followed by next delta + trailing legitimate ellipsis on clean completion.
    sid_c = "s-clean-ellipsis"
    handle_c = _ScriptedMuseHandle(
        [
            _item_delta(sid_c, "i-c", "Wait…"),
            _item_delta(sid_c, "i-c", " still going…"),
            _item_completed(sid_c, "i-c", "Wait… still going…", truncated=False),
            _turn_completed(sid_c),
        ]
    )
    chunks_c = _run_stream(MuseMspDriver(), handle_c, mode)
    assert "".join(c.text for c in chunks_c if c.text) == "Wait… still going…"

    # D. Legitimate trailing ellipsis flushed on clean turn/completed even if item/completed is omitted.
    sid_d = "s-term-flush"
    handle_d = _ScriptedMuseHandle(
        [
            _item_delta(sid_d, "i-d", "Trailing…"),
            _turn_completed(sid_d),
        ]
    )
    chunks_d = _run_stream(MuseMspDriver(), handle_d, mode)
    assert "".join(c.text for c in chunks_d if c.text) == "Trailing…"

    # E. Legitimate mid-stream ellipsis + synthetic ellipsis at end -> exact full_text.
    sid_e = "s-mid-and-synth"
    full_e = "Wait… what happened next is complete!"
    handle_e = _ScriptedMuseHandle(
        [
            _item_delta(sid_e, "i-e", "Wait…"),
            _item_delta(sid_e, "i-e", " what happened…"),
            _item_completed(
                sid_e,
                "i-e",
                "Wait… what happened…",
                truncated=True,
                output_ref={"id": "out-e", "byteLen": len(full_e.encode("utf-8"))},
            ),
            _turn_completed(sid_e),
        ],
        on_read_output=_make_paged_responder(full_e),
    )
    chunks_e = _run_stream(MuseMspDriver(), handle_e, mode)
    assert "".join(c.text for c in chunks_e if c.text) == full_e


@pytest.mark.parametrize("mode", ["plain", "mcp"])
def test_interleaved_deltas_and_notifications_are_preserved_not_discarded(
    mode: str,
) -> None:
    sid = "s-interleaved"
    full_item1 = "FIRST_PART_" + "X" * 200 + "_END1"
    streamed_item1 = full_item1[:80] + "…"
    output_ref = {"id": "out-int", "byteLen": len(full_item1.encode("utf-8"))}
    usage_notif = _rpc(
        {
            "jsonrpc": "2.0",
            "method": "session/tokenUsage",
            "params": {
                "sessionId": sid,
                "usage": {"inputTokens": 11, "outputTokens": 22},
            },
        }
    )
    interleaved_delta_a = _item_delta(sid, "i-2", "INTERLEAVED_A-")
    interleaved_delta_b = _item_delta(sid, "i-2", "INTERLEAVED_B")
    interleaved_done = _turn_completed(sid)

    handle = _ScriptedMuseHandle(
        [
            _item_delta(sid, "i-1", streamed_item1),
            _item_completed(
                sid, "i-1", streamed_item1, truncated=True, output_ref=output_ref
            ),
        ],
        on_read_output=_make_paged_responder(
            full_item1,
            [100, 999],
            pre_page_frames={
                0: [usage_notif, interleaved_delta_a],
                1: [interleaved_delta_b, interleaved_done],
            },
        ),
    )
    driver = MuseMspDriver()
    chunks = _run_stream(driver, handle, mode)

    emitted = [c.text for c in chunks if c.text]
    assert emitted == [
        full_item1[:80],
        full_item1[80:],
        "INTERLEAVED_A-",
        "INTERLEAVED_B",
    ]
    assert "".join(emitted) == full_item1 + "INTERLEAVED_A-INTERLEAVED_B"
    assert chunks[-1].is_terminal is True
    assert driver.last_late_usage is not None
    assert driver.pop_buffered_line(handle) == (False, None)


def test_commentary_item_started_recovers_into_reasoning_field() -> None:
    sid, item_id = "s-reason", "i-reason"
    full_reasoning = "Thinking step 1 -> step 2 -> final thought"
    streamed = full_reasoning[:15] + "…"
    output_ref = {"id": "out-r", "byteLen": len(full_reasoning.encode("utf-8"))}
    item_started = _rpc(
        {
            "jsonrpc": "2.0",
            "method": "item/started",
            "params": {
                "sessionId": sid,
                "item": {
                    "itemId": item_id,
                    "kind": "assistantMessage",
                    "messagePhase": "commentary",
                },
            },
        }
    )
    handle = _ScriptedMuseHandle(
        [
            item_started,
            _item_delta(sid, item_id, streamed),
            # Deliberately omit messagePhase on item/completed to verify state-based routing.
            _item_completed(
                sid,
                item_id,
                streamed,
                truncated=True,
                output_ref=output_ref,
                message_phase=None,
            ),
            _turn_completed(sid),
        ],
        on_read_output=_make_paged_responder(full_reasoning),
    )
    driver = MuseMspDriver()
    chunks = list(runtime_wire._stream_plain(driver, handle, {}, 5.0))
    assert [c.text for c in chunks if c.text] == []
    reasoning_parts = [c.reasoning for c in chunks if c.reasoning]
    assert reasoning_parts == [full_reasoning[:15], full_reasoning[15:]]
    assert "".join(reasoning_parts) == full_reasoning


@pytest.mark.parametrize(
    ("scenario", "expected_match"),
    [
        ("missing_ref", "muse_output_recovery_missing_output_ref"),
        ("empty_ref", "muse_output_recovery_missing_output_ref"),
        ("rpc_error", "muse_output_recovery_rpc_error:-32601"),
        ("bad_offset", "muse_output_recovery_bad_offset"),
        ("bytelen_mismatch", "muse_output_recovery_bytelen_mismatch"),
        ("bad_encoding", "muse_output_recovery_bad_media_type"),
        ("bad_media_type", "muse_output_recovery_bad_media_type"),
        ("no_progress", "muse_output_recovery_no_progress"),
        ("invalid_utf8_surrogate", "muse_output_recovery_invalid_utf8"),
        ("prefix_mismatch", "muse_output_recovery_prefix_mismatch"),
        ("timeout", "muse_output_recovery_timeout"),
        ("eof", "muse_output_recovery_eof"),
    ],
)
def test_recovery_failures_raise_and_never_yield_successful_terminal(
    scenario: str, expected_match: str
) -> None:
    sid, item_id = "s-fail", "i-fail"
    output_ref: dict[str, Any] | None = {"id": "out-err", "byteLen": 20}
    if scenario == "missing_ref":
        output_ref = None
    elif scenario == "empty_ref":
        output_ref = {}

    def responder(msg: dict[str, Any]) -> list[str]:
        rid = int(msg["id"])
        if scenario == "rpc_error":
            return [
                _rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32601, "message": "methodNotFound"},
                    }
                )
            ]
        if scenario == "bad_offset":
            return [_read_output_response(rid, "01234567890123456789", 5, eof=True)]
        if scenario == "bytelen_mismatch":
            return [_read_output_response(rid, "short", 0, eof=True, byte_len=99)]
        if scenario == "bad_encoding":
            return [
                _read_output_response(
                    rid, "01234567890123456789", 0, eof=True, encoding="base64"
                )
            ]
        if scenario == "bad_media_type":
            return [
                _read_output_response(
                    rid,
                    "01234567890123456789",
                    0,
                    eof=True,
                    media_type="application/octet-stream",
                )
            ]
        if scenario == "no_progress":
            return [_read_output_response(rid, "", 0, eof=False, byte_len=0)]
        if scenario == "invalid_utf8_surrogate":
            return [
                f'{{"jsonrpc":"2.0","id":{rid},"result":{{"content":"\\ud800","offsetBytes":0,"byteLen":3,"eof":true,"encoding":"utf8","mediaType":"text/plain"}}}}'
            ]
        if scenario == "prefix_mismatch":
            return [_read_output_response(rid, "ZZZZZZZZZZZZZZZZZZZZ", 0, eof=True)]
        return []

    handle = _ScriptedMuseHandle(
        [
            _item_delta(sid, item_id, "01234…"),
            _item_completed(
                sid, item_id, "01234…", truncated=True, output_ref=output_ref
            ),
            _turn_completed(sid),
        ],
        on_read_output=responder,
        timeout_when_empty=(scenario == "timeout"),
    )
    if scenario in {"timeout", "eof"}:
        # Remove queued turn/completed so wait hits timeout/eof immediately.
        _ = handle._queue.pop()
    driver = MuseMspDriver()
    yielded: list[Any] = []
    with pytest.raises(RuntimeError, match=expected_match):
        for chunk in runtime_wire._stream_plain(driver, handle, {}, 0.2):
            yielded.append(chunk)
    assert not any(c.is_terminal for c in yielded)


def test_invalid_utf8_bytes_in_extract_and_page_validation() -> None:
    with pytest.raises(RuntimeError, match="muse_output_recovery_invalid_utf8"):
        _ = extract_recovered_suffix(b"\xff\xfe", b"")
    with pytest.raises(RuntimeError, match="muse_output_recovery_bad_eof"):
        _ = parse_item_read_output_page(
            {
                "content": "ok",
                "offsetBytes": 0,
                "byteLen": 2,
                "eof": "yes",
                "encoding": "utf8",
                "mediaType": "text/plain",
            },
            0,
        )


def test_muse_env_preserves_home_and_isolates_xdg_and_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_home = tmp_path / "real_home"
    (real_home / ".config" / "muse").mkdir(parents=True)
    _ = (real_home / ".config" / "muse" / "auth.json").write_text(
        '{"access":"tok"}', encoding="utf-8"
    )
    _ = (real_home / ".config" / "muse" / "settings.json").write_text(
        '{"provider":"meta","hooks":["x"]}', encoding="utf-8"
    )
    _ = (real_home / ".config" / "muse" / "AGENTS.md").write_text(
        "canon", encoding="utf-8"
    )
    before_entries = sorted(p.relative_to(real_home) for p in real_home.rglob("*"))

    trusted = {"HOME": str(real_home), "PATH": "/usr/bin:/bin"}
    # 1. Zero-Canon env
    zc_root = tmp_path / "zc_root"
    zc_env = build_muse_zero_canon_env(
        None, "/opt/bin/muse", str(zc_root), server_env=trusted
    )
    assert zc_env["HOME"] == str(real_home)
    assert zc_env["BRIDGE_ZERO_CANON"] == "1"
    for key in _XDG_AND_TMP_KEYS:
        target = Path(zc_env[key]).resolve()
        assert target.is_relative_to(zc_root.resolve())
        assert stat.S_IMODE(target.stat().st_mode) == 0o700

    # 2. Clean-CLI-home env (with and without explicit turn_sandbox)
    clean_root = tmp_path / "clean_root"
    clean_trusted = {
        **trusted,
        "BRIDGE_STDIO_CLEAN_CLI_HOME_ENABLED": "1",
        "BRIDGE_STDIO_CLEAN_CLI_HOME_ROOT": str(clean_root),
    }
    clean_env_no_sb = build_muse_env(
        None, "/opt/bin/muse", turn_sandbox=None, server_env=clean_trusted
    )
    assert clean_env_no_sb["HOME"] == str(real_home)
    for key in _XDG_AND_TMP_KEYS:
        assert Path(clean_env_no_sb[key]).resolve().is_relative_to(clean_root.resolve())

    sb_dir = tmp_path / "turn_sb"
    sb_dir.mkdir()
    clean_env_sb = build_muse_env(
        None, "/opt/bin/muse", turn_sandbox=str(sb_dir), server_env=clean_trusted
    )
    assert clean_env_sb["HOME"] == str(real_home)
    for key in _XDG_AND_TMP_KEYS:
        assert Path(clean_env_sb[key]).resolve().is_relative_to(clean_root.resolve())

    # 3. Persisted keyed Muse zero-canon reuse preserves real HOME and isolates XDG/TMPDIR
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", frozenset())
    monkeypatch.setattr(zc_env_guard, "DEFAULT_ZC_SLOTS_ROOT", tmp_path / "zc-slots")
    driver = MuseMspDriver()
    with zero_canon_isolation(
        driver, "Zero-Canon", keyed_slot_id="muse-key-1", persist=True
    ) as iso1:
        env1 = iso1.env(trusted)
        assert env1 is not None and env1["HOME"] == str(real_home)
        for key in _XDG_AND_TMP_KEYS:
            assert (
                Path(env1[key]).resolve().is_relative_to(Path(str(iso1.root)).resolve())
            )
    with zero_canon_isolation(
        driver, "Zero-Canon", keyed_slot_id="muse-key-1", persist=True
    ) as iso2:
        env2 = iso2.env(trusted)
        assert env2 is not None and env2["HOME"] == str(real_home)
        assert env2["TMPDIR"] == env1["TMPDIR"]
        for key in _XDG_AND_TMP_KEYS:
            assert (
                Path(env2[key]).resolve().is_relative_to(Path(str(iso2.root)).resolve())
            )

    # 4. Non-Muse driver still fails closed if it tries to keep real HOME.
    non_muse = SimpleNamespace(
        protocol="stream-json",
        build_zero_canon_env=lambda base, root: {
            "HOME": str(real_home),
            "XDG_CONFIG_HOME": str(Path(root) / ".config"),
        },
    )
    iso_other = ZeroCanonIsolation(non_muse, str(tmp_path / "other_root"))
    with pytest.raises(RuntimeError, match="zero_canon_standard_home_leak"):
        _ = iso_other.env(trusted)

    # Real HOME must remain completely untouched.
    after_entries = sorted(p.relative_to(real_home) for p in real_home.rglob("*"))
    assert after_entries == before_entries


@pytest.mark.parametrize("host_tmpdir", [None, "/tmp"])
def test_muse_zero_canon_tmpdir_with_turn_sandbox_and_prepare_runtime_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_tmpdir: str | None
) -> None:
    real_home = tmp_path / "real_home"
    (real_home / ".config" / "muse").mkdir(parents=True)
    _ = (real_home / ".config" / "muse" / "auth.json").write_text(
        '{"access":"tok"}', encoding="utf-8"
    )
    _ = (real_home / ".config" / "muse" / "settings.json").write_text(
        '{"provider":"meta"}', encoding="utf-8"
    )
    fake_bin = tmp_path / "muse"
    _ = fake_bin.write_bytes(b"#!/bin/sh\nexit 0\n")
    bin_sha = hashlib.sha256(fake_bin.read_bytes()).hexdigest()
    external_sandbox = tmp_path / "external_turn_sandbox"
    external_sandbox.mkdir()

    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    if host_tmpdir is None:
        monkeypatch.delenv("TMPDIR", raising=False)
    else:
        monkeypatch.setenv("TMPDIR", host_tmpdir)

    # 1. Direct build_muse_env(..., turn_sandbox=<non-empty>, zero_canon_home=...) routes TMPDIR inside zc_home.
    direct_zc = tmp_path / "direct_zc_home"
    server_env = {"HOME": str(real_home), "PATH": "/usr/bin:/bin"}
    if host_tmpdir is not None:
        server_env["TMPDIR"] = host_tmpdir
    env_direct = build_muse_env(
        None,
        str(fake_bin),
        turn_sandbox=str(external_sandbox),
        server_env=server_env,
        zero_canon_home=str(direct_zc),
    )
    assert env_direct["HOME"] == str(real_home)
    direct_tmp = Path(env_direct["TMPDIR"]).resolve()
    assert direct_tmp == (direct_zc / "tmp").resolve()
    assert direct_tmp.is_relative_to(direct_zc.resolve())
    assert stat.S_IMODE(direct_tmp.stat().st_mode) == 0o700

    # 2. prepare_runtime_spec() accepts env for both ephemeral and persisted keyed Muse Zero-Canon
    # even when driver passes an external turn_sandbox and host TMPDIR is missing or /tmp.
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", frozenset())
    monkeypatch.setattr(zc_env_guard, "DEFAULT_ZC_SLOTS_ROOT", tmp_path / "zc-slots")
    driver = MuseMspDriver(
        {"technical_ref": {"binary_path": str(fake_bin), "binary_sha256": bin_sha}}
    )
    orig_zc_env = driver.build_zero_canon_env

    def _zc_env_with_external_sandbox(
        base_env: dict[str, str], root: str
    ) -> dict[str, str]:
        del base_env
        return build_muse_env(
            None,
            str(fake_bin),
            turn_sandbox=str(external_sandbox),
            server_env=server_env,
            zero_canon_home=str(Path(root) / "home"),
        )

    monkeypatch.setattr(driver, "build_zero_canon_env", _zc_env_with_external_sandbox)
    envelope = SimpleNamespace(
        model="muse-ember-1.0",
        effort="medium",
        cwd_norm=str(tmp_path),
        fwd_env={},
        exec_plan=None,
    )
    with zero_canon_isolation(driver, "Zero-Canon") as iso_eph:
        _argv, _cwd, spawn_env = runtime_wire.prepare_runtime_spec(
            driver, envelope, [str(fake_bin), "serve"], iso_eph
        )
        assert spawn_env is not None
        assert spawn_env["HOME"] == str(real_home)
        for key in _XDG_AND_TMP_KEYS:
            target = Path(spawn_env[key]).resolve()
            assert target.is_relative_to(Path(str(iso_eph.root)).resolve())
            assert stat.S_IMODE(target.stat().st_mode) == 0o700

    # 3. Persisted keyed reuse (turn 1 + turn 2) via prepare_runtime_spec() keeps TMPDIR inside root.
    monkeypatch.setattr(driver, "build_zero_canon_env", orig_zc_env)
    setattr(driver, "_verified_binary_path", str(fake_bin))
    slot_key = f"muse-tmpdir-key-{host_tmpdir or 'unset'}"
    with zero_canon_isolation(
        driver, "Zero-Canon", keyed_slot_id=slot_key, persist=True
    ) as iso1:
        _a1, _c1, env1 = runtime_wire.prepare_runtime_spec(
            driver, envelope, [str(fake_bin), "serve"], iso1
        )
        assert env1 is not None
        root_path = Path(str(iso1.root)).resolve()
        assert env1["HOME"] == str(real_home)
        assert Path(env1["TMPDIR"]).resolve().is_relative_to(root_path)
    with zero_canon_isolation(
        driver, "Zero-Canon", keyed_slot_id=slot_key, persist=True
    ) as iso2:
        _a2, _c2, env2 = runtime_wire.prepare_runtime_spec(
            driver, envelope, [str(fake_bin), "serve"], iso2
        )
        assert env2 is not None
        assert env2["HOME"] == str(real_home)
        assert env2["TMPDIR"] == env1["TMPDIR"]
        assert Path(env2["TMPDIR"]).resolve().is_relative_to(root_path)

        # Symlinking persisted home/tmp outside root MUST fail closed.
        persisted_tmp = Path(env2["TMPDIR"])
        persisted_tmp.rmdir()
        persisted_tmp.symlink_to(external_sandbox)
        with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
            _ = build_persisted_zc_env(driver, server_env, str(iso2.root))


def test_muse_retaining_driver_multi_turn_reuse_with_output_recovery() -> None:
    driver = MuseRetainingDriver()
    spec = TurnMcpSessionSpec(
        mcp_url="http://127.0.0.1:45555/mcp/nonce",
        bearer_token="tok-123",
        server_name="bridge",
        suppress_host_tools=False,
        emulate_tools=True,
        clean_cli_home=False,
        allowed_tool_names=frozenset({"alpha"}),
        tool_schemas_digest="digest-1",
        persistent_gateway=True,
        gateway_kind="persistent",
        gateway_epoch=1,
    )
    full_turn1 = "TURN1_START_" + "Z" * 180 + "_TURN1_END"
    streamed_turn1 = full_turn1[:60] + "…"
    handle = _ScriptedMuseHandle(
        on_read_output=_make_paged_responder(full_turn1, [80, 999])
    )

    # Turn 1: starts new session, recovers truncated output, retains session.
    ctx1: dict[str, Any] = {
        "conversation_key": "conv-multi",
        "principal_hash": "prin-1",
        "review_profile": "standard",
        "cwd": "/tmp/ws",
        "tracker_action": "full",
    }
    with TurnWireSessionScope.bind(spec):
        assert driver.prepare_turn(handle, ctx1, timeout_s=5.0) is True
        sid1 = str(ctx1["_msp_session_id"])
        _ = driver.encode_turn("turn-1 prompt", ctx1)
        handle.enqueue(
            _item_delta(sid1, "i-t1", streamed_turn1),
            _item_completed(
                sid1,
                "i-t1",
                streamed_turn1,
                truncated=True,
                output_ref={"id": "out-t1", "byteLen": len(full_turn1.encode("utf-8"))},
            ),
            _turn_completed(sid1),
        )
        chunks1 = list(runtime_wire._stream_plain(driver, handle, ctx1, 5.0))
        emitted1 = [c.text for c in chunks1 if c.text]
        assert emitted1 == [full_turn1[:60], full_turn1[60:]]
        assert "".join(emitted1) == full_turn1
        ctx1["_turn_ok"] = True
        assert driver.perform_turn_teardown(handle, ctx1, timeout_s=2.0) is True

    # Turn 2: reuses the SAME session without issuing a second session/start.
    ctx2: dict[str, Any] = {
        "conversation_key": "conv-multi",
        "principal_hash": "prin-1",
        "review_profile": "standard",
        "cwd": "/tmp/ws",
        "tracker_action": "delta",
    }
    with TurnWireSessionScope.bind(spec) as scope2:
        assert driver.prepare_turn(handle, ctx2, timeout_s=5.0) is True
        sid2 = str(ctx2["_msp_session_id"])
        assert sid2 == sid1
        cancel_payload = scope2.build_cancel_payload(
            {"turn_id": "t-2"}, lease_token=scope2.lease_token
        )
        assert cancel_payload is not None
        assert json.loads(cancel_payload)["params"]["sessionId"] == sid1
        _ = driver.encode_turn("turn-2 prompt", ctx2)
        handle.enqueue(
            _item_delta(sid2, "i-t2", "turn-2 reply"),
            _item_completed(sid2, "i-t2", "turn-2 reply", truncated=False),
            _turn_completed(sid2),
        )
        chunks2 = list(runtime_wire._stream_plain(driver, handle, ctx2, 5.0))
        assert [c.text for c in chunks2 if c.text] == ["turn-2 reply"]
        ctx2["_turn_ok"] = True
        assert driver.perform_turn_teardown(handle, ctx2, timeout_s=2.0) is True

    starts = [m for m in handle.sent if m.get("method") == "session/start"]
    leaves = [m for m in handle.sent if m.get("method") == "session/leave"]
    assert len(starts) == 1
    assert len(leaves) == 0


def _drain_replay(driver: MuseMspDriver, handle: Any) -> list[Any]:
    items: list[Any] = []
    while True:
        has_item, item = driver.pop_buffered_line(handle)
        if not has_item:
            return items
        items.append(item)


def test_send_and_wait_ack_scans_replay_preserves_non_ack_and_reads_transport_ack() -> (
    None
):
    sid = "01960000-0000-7000-8000-0000000000a1"
    driver = MuseMspDriver()
    transport_usage = _rpc(
        {
            "jsonrpc": "2.0",
            "method": "session/tokenUsage",
            "params": {
                "sessionId": sid,
                "usage": {"inputTokens": 7, "outputTokens": 3},
            },
        }
    )
    handle = _ScriptedMuseHandle([transport_usage], ack_leave=True)
    notif_delta = TaggedLine(
        line=_item_delta(sid, "i-buf", "buffered-delta"), generation=1, pid=42
    )
    stderr_item = TaggedLine(
        line="stderr diagnostic", generation=1, pid=42, is_stderr=True
    )
    foreign_resp = TaggedLine(
        line=_rpc({"jsonrpc": "2.0", "id": 999, "result": {"other": True}}),
        generation=1,
        pid=42,
    )
    for item in (notif_delta, stderr_item, foreign_resp):
        driver.buffer_interleaved_line(handle, item)

    assert (
        driver.perform_turn_teardown(handle, {"_msp_session_id": sid}, timeout_s=1.0)
        is True
    )
    assert driver.last_late_usage is not None
    assert (
        driver.last_late_usage.input_tokens,
        driver.last_late_usage.output_tokens,
    ) == (7, 3)

    remaining = _drain_replay(driver, handle)
    assert remaining[:3] == [notif_delta, stderr_item, foreign_resp]
    assert len(remaining) == 4
    assert isinstance(remaining[3], TaggedLine)
    assert remaining[3].line == transport_usage

    # Real ACK already sitting in replay between non-ACK frames is matched without losing neighbors.
    handle2 = _ScriptedMuseHandle([], ack_leave=False)
    notif_before = TaggedLine(
        line=_item_delta(sid, "i-pre", "before"), generation=1, pid=42
    )
    notif_after = TaggedLine(
        line=_item_delta(sid, "i-post", "after"), generation=1, pid=42
    )
    expected_id = driver._next_id
    replay_ack = TaggedLine(
        line=_rpc({"jsonrpc": "2.0", "id": expected_id, "result": {"sessionId": sid}}),
        generation=1,
        pid=42,
    )
    for item in (notif_before, replay_ack, notif_after):
        driver.buffer_interleaved_line(handle2, item)

    assert (
        driver.perform_turn_teardown(handle2, {"_msp_session_id": sid}, timeout_s=0.2)
        is True
    )
    assert _drain_replay(driver, handle2) == [notif_before, notif_after]


def test_send_and_wait_ack_without_real_ack_returns_false_and_preserves_replay() -> (
    None
):
    sid = "01960000-0000-7000-8000-0000000000a2"
    driver = MuseMspDriver()
    transport_notif = _item_delta(sid, "i-wire", "wire-only-notif")
    handle = _ScriptedMuseHandle([transport_notif], ack_leave=False)
    notif_delta = TaggedLine(
        line=_item_delta(sid, "i-buf", "still-here"), generation=1, pid=42
    )
    stderr_item = TaggedLine(line="stderr noise", generation=1, pid=42, is_stderr=True)
    foreign_resp = TaggedLine(
        line=_rpc({"jsonrpc": "2.0", "id": 777, "result": {}}),
        generation=1,
        pid=42,
    )
    for item in (notif_delta, stderr_item, foreign_resp):
        driver.buffer_interleaved_line(handle, item)

    assert (
        driver.perform_turn_teardown(handle, {"_msp_session_id": sid}, timeout_s=0.1)
        is False
    )
    remaining = _drain_replay(driver, handle)
    assert remaining[:3] == [notif_delta, stderr_item, foreign_resp]
    assert len(remaining) == 4
    assert isinstance(remaining[3], TaggedLine)
    assert remaining[3].line == transport_notif


@pytest.mark.parametrize("mode", ["plain", "mcp"])
@pytest.mark.parametrize("ack_leave", [False, True])
def test_recovery_error_teardown_with_buffered_notification_does_not_mask_missing_ack(
    mode: str, ack_leave: bool
) -> None:
    sid = "01960000-0000-7000-8000-0000000000a3"
    full_text = "PREFIX_" + "A" * 120 + "_SUFFIX"
    streamed = full_text[:40] + "…"
    output_ref = {"id": "out-f007", "byteLen": len(full_text.encode("utf-8"))}
    buffered_delta = _item_delta(sid, "i-interleaved", "late-delta")
    foreign_resp = _rpc({"jsonrpc": "2.0", "id": 888, "result": {"stale": True}})
    transport_extra = _item_delta(sid, "i-teardown", "during-leave")
    page_calls = 0

    def responder(msg: dict[str, Any]) -> list[str]:
        nonlocal page_calls
        rid = int(msg["id"])
        page_calls += 1
        if page_calls == 1:
            return [
                buffered_delta,
                foreign_resp,
                _read_output_response(rid, full_text[:60], 0, eof=False),
            ]
        return [
            _rpc(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32601, "message": "page2Failed"},
                }
            )
        ]

    handle = _ScriptedMuseHandle(
        [
            _item_delta(sid, "i-1", streamed),
            _item_completed(
                sid, "i-1", streamed, truncated=True, output_ref=output_ref
            ),
        ],
        on_read_output=responder,
        ack_leave=ack_leave,
    )
    driver = MuseMspDriver()
    with pytest.raises(RuntimeError, match="muse_output_recovery_rpc_error:-32601"):
        _ = _run_stream(driver, handle, mode)

    handle.enqueue(transport_extra)
    if ack_leave:
        runtime_wire.teardown_driver_turn(
            driver, handle, {"_msp_session_id": sid}, timeout_s=1.0
        )
    else:
        with pytest.raises(ResidentStreamError, match="turn teardown failed"):
            runtime_wire.teardown_driver_turn(
                driver, handle, {"_msp_session_id": sid}, timeout_s=0.1
            )

    preserved_lines = [
        item.line if hasattr(item, "line") else str(item)
        for item in _drain_replay(driver, handle)
    ]
    assert preserved_lines == [buffered_delta, foreign_resp, transport_extra]
