"""Bounded extraction of UTF-8 reasoning from protobuf step_payload field 20.3."""

from __future__ import annotations

from codecs import utf_8_decode
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Final

DEFAULT_MAX_STEP_BLOB_BYTES: Final[int] = 262144
_ROOT_TAG: Final[int] = (20 << 3) | 2
_TEXT_TAG: Final[int] = (3 << 3) | 2
_CANCEL_INTERVAL_TAGS: Final[int] = 64


class ProtoExtractStatus(str, Enum):
    OK = "ok"
    ABSENT = "absent"
    MALFORMED = "malformed"
    OVERSIZED = "oversized"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class ProtoReasoningExtract:
    """Byte length of the input blob and half-open text span before UTF-8 trim."""

    status: ProtoExtractStatus
    text: str
    raw_byte_len: int
    chosen_span: tuple[int, int] | None = None
    trimmed_utf8_bytes: int = 0


class _Malformed(Exception):
    pass


class _Cancelled(Exception):
    pass


def _byte_view(raw: bytes | bytearray | memoryview) -> memoryview:
    data = memoryview(raw)
    if data.ndim == 1 and data.format == "B":
        return data
    if not data.c_contiguous:
        raise _Malformed
    return data.cast("B")


def _check_cancelled(is_cancelled: Callable[[], bool] | None) -> None:
    if is_cancelled is not None and is_cancelled():
        raise _Cancelled


def _varint(data: memoryview, pos: int, end: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if pos >= end:
            raise _Malformed
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:  # Only one bit remains in a uint64.
            raise _Malformed
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, pos
    raise _Malformed


def _field(data: memoryview, pos: int, end: int) -> tuple[int, int, int]:
    """Return the tag and payload bounds, never crossing the parent message."""
    tag, pos = _varint(data, pos, end)
    if not 1 <= tag >> 3 < 1 << 29:
        raise _Malformed
    wire = tag & 7
    if wire == 0:
        _, stop = _varint(data, pos, end)
    elif wire == 1:
        stop = pos + 8
    elif wire == 2:
        length, pos = _varint(data, pos, end)
        stop = pos + length
    elif wire == 5:
        stop = pos + 4
    else:
        raise _Malformed
    if stop > end:
        raise _Malformed
    return tag, pos, stop


def _last_text_span(
    data: memoryview, is_cancelled: Callable[[], bool] | None
) -> tuple[int, int] | None:
    """Walk both levels in wire order, keeping only the last nonempty span."""
    chosen = None
    root_end = None
    pos = tags = 0
    while pos < len(data):
        if pos == root_end:
            root_end = None
        tag, start, pos = _field(data, pos, root_end or len(data))
        tags += 1
        if tags % _CANCEL_INTERVAL_TAGS == 0:
            _check_cancelled(is_cancelled)
        if root_end is None:
            if tag == _ROOT_TAG:
                root_end, pos = pos, start
        elif tag == _TEXT_TAG and start < pos:
            chosen = (start, pos)
    return chosen


def _decode(
    data: memoryview, span: tuple[int, int], final: bool
) -> ProtoReasoningExtract:
    start, stop = span
    payload = data[start:stop]
    # The incremental codec consumes malformed bytes but leaves an incomplete
    # trailing character for the next snapshot unless this is the final one.
    buffer = payload if payload.c_contiguous else bytes(payload)
    text, consumed = utf_8_decode(buffer, "replace", final)
    return ProtoReasoningExtract(
        ProtoExtractStatus.OK, text, len(data), span, len(payload) - consumed
    )


def extract_step_reasoning_text(
    raw: bytes | bytearray | memoryview | None,
    *,
    final: bool = False,
    max_blob_bytes: int = DEFAULT_MAX_STEP_BLOB_BYTES,
    is_cancelled: Callable[[], bool] | None = None,
) -> ProtoReasoningExtract:
    """Validate the entire snapshot before exposing any text."""
    if max_blob_bytes <= 0:
        raise ValueError("max_blob_bytes must be positive")
    if raw is None:
        return ProtoReasoningExtract(ProtoExtractStatus.ABSENT, "", 0)
    size = raw.nbytes if isinstance(raw, memoryview) else len(raw)
    if size == 0:
        return ProtoReasoningExtract(ProtoExtractStatus.ABSENT, "", 0)
    if size > max_blob_bytes:
        return ProtoReasoningExtract(ProtoExtractStatus.OVERSIZED, "", size)

    try:
        data = _byte_view(raw)
        span = _last_text_span(data, is_cancelled)
    except _Cancelled:
        return ProtoReasoningExtract(ProtoExtractStatus.CANCELLED, "", size)
    except _Malformed:
        return ProtoReasoningExtract(ProtoExtractStatus.MALFORMED, "", size)
    if span is None:
        return ProtoReasoningExtract(ProtoExtractStatus.ABSENT, "", size)
    return _decode(data, span, final)
