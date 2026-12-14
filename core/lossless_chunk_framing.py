"""Pure opt-in framed chunking for multi-frame lossless prompts (BND-001: zero I/O)."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping
from typing import Final

from core.lossless_chunker import (
    ENVELOPE_OVERHEAD_BYTES,
    JSON_QUOTES_OVERHEAD_BYTES,
    ChunkLimitExceededError,
    _json_char_utf8_bytes,
    encode_user_ndjson_frame,
)
from core.lossless_contracts import (
    DEFAULT_MAX_CHUNKS,
    DEFAULT_SAFE_FRAME_BYTES,
    HARD_FRAME_CLAMP_BYTES,
    ChunkFrame,
)

FLAG_CHUNK_FRAMING: Final[str] = "AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED"
_FALSY_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})

_SYN_TMPL: Final[str] = (
    "[BRIDGE_CHUNK {idx}/{total} BUFFER_ONLY nonce={nonce} "
    "DO_NOT_ACT DO_NOT_CALL_TOOLS ACK_ONLY]\n<<<CHUNK_DATA>>>\n{body}\n<<<END_CHUNK_DATA>>>"
)
_FINAL_TMPL: Final[str] = (
    "[BRIDGE_CHUNK {idx}/{total} FINAL nonce={nonce} REASSEMBLE_AND_ANSWER]\n"
    "<<<CHUNK_DATA>>>\n{body}\n<<<END_CHUNK_DATA>>>"
)
_TOOL_EMULATION_REMINDER: Final[str] = (
    "\n[TOOL_EMULATION_REMINDER: Use ONLY <tool_call>{\"name\":\"...\",\"arguments\":{...}}</tool_call> "
    "for tools declared in chunk 1; NEVER call built-in tools.]"
)
_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    r"^\[BRIDGE_CHUNK \d+/\d+ (?:BUFFER_ONLY|FINAL) nonce=[^\]]+\]\n"
    r"<<<CHUNK_DATA>>>\n(.*)\n<<<END_CHUNK_DATA>>>(?:\n\[TOOL_EMULATION_REMINDER:[^\]]+\])?$",
    re.DOTALL,
)


def is_chunk_framing_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Enabled by default; explicit 0/false/no/off kill-switch disables framing."""
    source = os.environ if environ is None else environ
    raw = str(source.get(FLAG_CHUNK_FRAMING, "")).strip().lower()
    return raw not in _FALSY_VALUES


def _worst_case_marker_overhead(
    max_chunks: int, nonce: str, *, tool_emulation: bool = False
) -> int:
    """Worst-case UTF-8 + JSON-escaped overhead across synthetic and final wrappers."""
    syn = _SYN_TMPL.format(idx=max_chunks, total=max_chunks, nonce=nonce, body="")
    fin = _FINAL_TMPL.format(idx=max_chunks, total=max_chunks, nonce=nonce, body="")
    if tool_emulation:
        fin += _TOOL_EMULATION_REMINDER
    syn_b = len(json.dumps(syn, ensure_ascii=False).encode("utf-8")) - 2
    fin_b = len(json.dumps(fin, ensure_ascii=False).encode("utf-8")) - 2
    return max(syn_b, fin_b)


def _wrap_chunk_text(
    body: str,
    idx: int,
    total: int,
    nonce: str,
    *,
    is_final: bool,
    tool_emulation: bool = False,
) -> str:
    tmpl = _FINAL_TMPL if is_final else _SYN_TMPL
    wrapped = tmpl.format(idx=idx, total=total, nonce=nonce, body=body)
    if is_final and tool_emulation and total > 1:
        wrapped += _TOOL_EMULATION_REMINDER
    return wrapped


def unwrap_framed_chunk_text(wrapped: str) -> str:
    """Extract raw body text from a framed chunk; returns input unchanged if unframed."""
    match = _MARKER_RE.match(wrapped)
    return match.group(1) if match else wrapped


def framed_body_budget(
    safe_frame_bytes: int, max_chunks: int, nonce: str, *, tool_emulation: bool = False,
) -> int:
    """Share the exact escaped marker budget between admission and serialization."""
    if safe_frame_bytes > HARD_FRAME_CLAMP_BYTES:
        raise ValueError(f"safe_frame_bytes={safe_frame_bytes} exceeds clamp {HARD_FRAME_CLAMP_BYTES}")
    budget = safe_frame_bytes - ENVELOPE_OVERHEAD_BYTES - JSON_QUOTES_OVERHEAD_BYTES
    budget -= _worst_case_marker_overhead(max_chunks, nonce, tool_emulation=tool_emulation)
    if budget <= 0:
        raise ValueError("safe_frame_bytes too small for chunk framing overhead")
    return budget


def count_framed_chunks(
    text: str, *, safe_frame_bytes: int, max_chunks: int, nonce: str = "00000000",
    tool_emulation: bool = False,
) -> int:
    """Count serialized slices without enforcing max_chunks, for early rejection."""
    budget = framed_body_budget(safe_frame_bytes, max_chunks, nonce, tool_emulation=tool_emulation)
    return len(_slice_by_json_budget(text, budget))


def iter_framed_ndjson_frames(
    text: str,
    *,
    safe_frame_bytes: int = DEFAULT_SAFE_FRAME_BYTES,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
    epoch: int = 1,
    nonce: str = "0",
    framing_enabled: bool = False,
    tool_emulation: bool = False,
) -> Iterator[ChunkFrame]:
    """Stream NDJSON frames with optional BUFFER_ONLY/FINAL directives bounded by safe_frame_bytes."""
    if not framing_enabled:
        from core.lossless_chunker import iter_ndjson_frames

        yield from iter_ndjson_frames(
            text, safe_frame_bytes=safe_frame_bytes, max_chunks=max_chunks, epoch=epoch
        )
        return

    body_budget = framed_body_budget(
        safe_frame_bytes, max_chunks, nonce, tool_emulation=tool_emulation
    )

    slices = _slice_by_json_budget(text, body_budget)
    total = len(slices)
    if total > max_chunks:
        raise ChunkLimitExceededError(
            f"framed chunk count {total} exceeds max_chunks={max_chunks}",
            estimated_chunks=total, max_chunks=max_chunks,
        )
    for i, body in enumerate(slices):
        is_last = i == total - 1
        wrapped = _wrap_chunk_text(
            body,
            i + 1,
            total,
            nonce,
            is_final=is_last,
            tool_emulation=tool_emulation,
        )
        ndjson = encode_user_ndjson_frame(wrapped)
        if len(ndjson) > safe_frame_bytes:
            raise ValueError(f"framed ndjson {len(ndjson)} > safe_frame_bytes={safe_frame_bytes}")
        yield ChunkFrame(
            index=i,
            total_hint=total,
            ndjson_bytes=ndjson,
            text_bytes=len(wrapped.encode("utf-8")),
            is_synthetic=not is_last,
            epoch=epoch,
        )


def _slice_by_json_budget(text: str, body_budget: int) -> list[str]:
    """Split text into slices whose JSON-escaped UTF-8 byte cost fits body_budget."""
    if not text:
        return [""]
    slices: list[str] = []
    start = 0
    used = 0
    for idx, ch in enumerate(text):
        cost = _json_char_utf8_bytes(ch)
        if used + cost > body_budget and idx > start:
            slices.append(text[start:idx])
            start = idx
            used = cost
        else:
            used += cost
    slices.append(text[start:])
    return slices
