"""Truncated 64 KiB output recovery (``item/readOutput``) and FIFO replay buffer for Muse MSP v1."""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import collections
import json
import threading
import time
import weakref
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, cast

from adapters.stdio_drivers.muse_codec import MuseDecodedChunk, sanitize_error_text
from core.stdio_resident.muse_teardown_usage import late_usage_from_frame
from core.stdio_resident.process_io import StdioIoError
from core.stdio_resident.protocol_driver import DecodedChunk

_MUSE_OUTPUT_MARKER_BYTES = "…".encode("utf-8")
_RECOVERABLE_ITEM_KINDS: frozenset[str] = frozenset(
    {"assistantMessage", "agentMessage", "message", "reasoning", "thought"}
)


def _encode_rpc(method: str, params: Mapping[str, Any], request_id: int | str) -> bytes:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "id": request_id, "params": dict(params)}
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class MuseReplayBuffer:
    """Thread-safe per-handle FIFO buffer preserving interleaved lines read during RPC waits."""

    def __init__(self) -> None:
        self._lock: threading.RLock = threading.RLock()
        self._queues: dict[int, collections.deque[Any]] = {}
        self._refs: dict[int, weakref.ref[Any]] = {}

    def _drop_id(self, handle_id: int) -> None:
        with self._lock:
            _ = self._queues.pop(handle_id, None), self._refs.pop(handle_id, None)

    def drop(self, handle: Any) -> None:
        self._drop_id(id(handle))

    def push(self, handle: Any, item: Any) -> None:
        hid = id(handle)
        with self._lock:
            self._queues.setdefault(hid, collections.deque()).append(item)
            if hid not in self._refs:
                try:
                    self._refs[hid] = weakref.ref(handle, lambda _r, key=hid: self._drop_id(key))
                except TypeError:
                    return

    def pop(self, handle: Any) -> tuple[bool, Any]:
        hid = id(handle)
        with self._lock:
            if not (queue := self._queues.get(hid)):
                return False, None
            item = queue.popleft()
            if not queue:
                _ = self._queues.pop(hid, None), self._refs.pop(hid, None)
            return True, item

    @staticmethod
    def item_text(item: Any) -> str:
        return "" if getattr(item, "is_stderr", False) else (item.line if hasattr(item, "line") else str(item))

    def pop_text(self, handle: Any) -> str | None:
        has_item, item = self.pop(handle)
        return self.item_text(item) if has_item else None

    def pop_matching_text(self, handle: Any, matcher: Callable[[str], bool]) -> str | None:
        """Scan FIFO for first non-stderr item matching ``matcher``, preserving skipped items in order."""
        hid = id(handle)
        with self._lock:
            if not (queue := self._queues.get(hid)):
                return None
            for idx, item in enumerate(queue):
                if getattr(item, "is_stderr", False):
                    continue
                text = self.item_text(item)
                if matcher(text):
                    del queue[idx]
                    if not queue:
                        _ = self._queues.pop(hid, None), self._refs.pop(hid, None)
                    return text
            return None


def clear_session_output(lock: Any, emitted: dict[tuple[str, str], dict[str, bytearray]], session_id: str) -> None:
    """Drop tracked output byte buffers belonging to ``session_id``."""
    with lock:
        for key in [k for k in emitted if k[0] == session_id]:
            _ = emitted.pop(key, None)


def flush_session_output(
    lock: Any, emitted: dict[tuple[str, str], dict[str, bytearray]], chunk: MuseDecodedChunk, session_id: str,
) -> MuseDecodedChunk:
    """Flush any uncompleted held markers for ``session_id`` on clean terminal and clear buffers."""
    with lock:
        entries = [emitted.pop(k) for k in [key for key in emitted if key[0] == session_id]]
    if getattr(chunk, "error", None):
        return chunk
    held_t = "".join(bytes(e["held_text"]).decode("utf-8") for e in entries if e.get("held_text"))
    held_r = "".join(bytes(e["held_reasoning"]).decode("utf-8") for e in entries if e.get("held_reasoning"))
    if held_t or held_r:
        return replace(chunk, text=held_t + chunk.text, reasoning=held_r + chunk.reasoning)
    return chunk


def build_item_read_output_msg(
    session_id: str, item_id: str, output_ref: Mapping[str, Any], offset_bytes: int, request_id: int | str,
) -> bytes:
    """Build a JSON-RPC ``item/readOutput`` request line."""
    if not session_id or not item_id or not output_ref:
        raise ValueError("invalid item/readOutput identity or outputRef")
    ref_id = output_ref.get("id")
    if not isinstance(ref_id, str) or not ref_id:
        raise ValueError("invalid item/readOutput outputRef id")
    if isinstance(offset_bytes, bool) or offset_bytes < 0:
        raise ValueError("invalid item/readOutput offsetBytes")
    params = {"sessionId": session_id, "itemId": item_id, "outputRef": ref_id, "offsetBytes": offset_bytes}
    return _encode_rpc("item/readOutput", params, request_id)


def parse_item_read_output_page(result: object, expected_offset: int) -> tuple[bytes, int, bool]:
    """Validate one ``item/readOutput`` result page; return content bytes, next offset, eof."""
    if not isinstance(result, Mapping):
        raise RuntimeError("muse_output_recovery_invalid_result")
    page = cast(Mapping[str, Any], result)
    content, offset, byte_len, eof = page.get("content"), page.get("offsetBytes"), page.get("byteLen"), page.get("eof")
    if not isinstance(content, str):
        raise RuntimeError("muse_output_recovery_missing_content")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset != expected_offset:
        raise RuntimeError("muse_output_recovery_bad_offset")
    if isinstance(byte_len, bool) or not isinstance(byte_len, int) or byte_len < 0:
        raise RuntimeError("muse_output_recovery_bad_bytelen")
    if not isinstance(eof, bool):
        raise RuntimeError("muse_output_recovery_bad_eof")
    if page.get("encoding") != "utf8" or page.get("mediaType") != "text/plain":
        raise RuntimeError("muse_output_recovery_bad_media_type")
    try:
        raw = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RuntimeError("muse_output_recovery_invalid_utf8") from exc
    if len(raw) != byte_len:
        raise RuntimeError("muse_output_recovery_bytelen_mismatch")
    if not eof and byte_len == 0:
        raise RuntimeError("muse_output_recovery_no_progress")
    return raw, offset + byte_len, eof


def missing_output_suffix(recovered: bytes, prefix: bytes, held: bytes = b"") -> bytes:
    """Return recovered bytes after an emitted prefix, resolving any held trailing ellipsis."""
    if held:
        if recovered.startswith(prefix + held) or (held == _MUSE_OUTPUT_MARKER_BYTES and prefix and recovered.startswith(prefix)):
            cut = len(prefix)
        else:
            raise RuntimeError("muse_output_recovery_prefix_mismatch")
    else:
        if not prefix:
            return recovered
        if not recovered.startswith(prefix):
            raise RuntimeError("muse_output_recovery_prefix_mismatch")
        cut = len(prefix)
    if cut > len(recovered):
        raise RuntimeError("muse_output_recovery_prefix_mismatch")
    while cut > 0 and cut < len(recovered) and (recovered[cut] & 0xC0) == 0x80:
        cut -= 1
    return recovered[cut:]


def extract_recovered_suffix(full_bytes: bytes, prefix_bytes: bytes, held_bytes: bytes = b"") -> str:
    """Validate full UTF-8 output and return only the not-yet-emitted suffix."""
    try:
        _ = full_bytes.decode("utf-8")
        return missing_output_suffix(full_bytes, prefix_bytes, held_bytes).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError("muse_output_recovery_invalid_utf8") from exc


def _apply_field_delta(entry: dict[str, bytearray], field: str, incoming: str) -> str:
    if not incoming:
        return ""
    held = entry[f"held_{field}"]
    combined = (held.decode("utf-8") + incoming) if held else incoming
    held.clear()
    if combined.endswith("…"):
        held.extend(_MUSE_OUTPUT_MARKER_BYTES)
        emitted = combined[:-1]
    else:
        emitted = combined
    if emitted:
        entry[field].extend(emitted.encode("utf-8"))
    return emitted


def track_muse_output(
    lock: Any, emitted: dict[tuple[str, str], dict[str, bytearray]], chunk: MuseDecodedChunk,
    session_id: str, method: object, params: Mapping[str, Any],
) -> MuseDecodedChunk:
    """Track emitted delta bytes, hold trailing ellipsis until resolved, and flush on clean completion."""
    if method in {"item.delta", "item/delta", "run.output.delta"}:
        item_id = str(params.get("itemId") or params.get("id") or "")
        if not session_id or not item_id or not (chunk.text or chunk.reasoning):
            return chunk
        with lock:
            entry = emitted.setdefault(
                (session_id, item_id),
                {"text": bytearray(), "reasoning": bytearray(), "held_text": bytearray(), "held_reasoning": bytearray()},
            )
            new_t, new_r = _apply_field_delta(entry, "text", chunk.text), _apply_field_delta(entry, "reasoning", chunk.reasoning)
        return replace(chunk, text=new_t, reasoning=new_r) if (new_t != chunk.text or new_r != chunk.reasoning) else chunk
    if method == "item/completed" and isinstance(raw_item := params.get("item"), Mapping):
        item = cast(Mapping[str, Any], raw_item)
        item_id = str(item.get("itemId") or item.get("id") or "")
        if session_id and item_id and item.get("truncated") is not True and not item.get("outputRef"):
            with lock:
                entry = emitted.pop((session_id, item_id), None)
            if entry is not None:
                held_t = bytes(entry["held_text"]).decode("utf-8")
                held_r = bytes(entry["held_reasoning"]).decode("utf-8")
                if held_t or held_r:
                    return replace(chunk, text=chunk.text + held_t, reasoning=chunk.reasoning + held_r)
    return chunk


def _read_raw_handle_line(driver: Any, handle: Any, remaining: float) -> Any:
    """Read one raw frame directly from ``handle`` without touching replay buffers."""
    for attr in ("read_line_outcome", "read_stdout_line_outcome"):
        if callable(outcome_fn := getattr(handle, attr, None)):
            try:
                kind, tagged = cast(tuple[str, Any], outcome_fn(timeout_s=remaining))
            except (OSError, ValueError, RuntimeError, StdioIoError) as exc:
                raise RuntimeError("muse_output_recovery_read_failed") from exc
            if kind == "timeout":
                raise RuntimeError("muse_output_recovery_timeout")
            if tagged is None:
                raise RuntimeError("muse_output_recovery_eof")
            return tagged
    if callable(read_fn := getattr(handle, "read_line", None)):
        try:
            if (tagged := read_fn(timeout_s=remaining)) is not None:
                return tagged
        except (OSError, ValueError, RuntimeError, StdioIoError) as exc:
            raise RuntimeError("muse_output_recovery_read_failed") from exc
        raise RuntimeError("muse_output_recovery_timeout")
    if (line := driver._read_line_with_timeout(getattr(handle, "stdout", handle), remaining)) is None:
        raise RuntimeError("muse_output_recovery_timeout")
    return line


def _wait_read_output_result(driver: Any, handle: Any, req_id: int, timeout_s: float) -> Mapping[str, Any]:
    deadline, buffer_fn = time.monotonic() + max(timeout_s, 0.0), getattr(driver, "buffer_interleaved_line", None)
    while (remaining := deadline - time.monotonic()) > 0:
        tagged = _read_raw_handle_line(driver, handle, remaining)
        if getattr(tagged, "is_stderr", False) or not (stripped := (tagged.line if hasattr(tagged, "line") else str(tagged)).strip()):
            continue
        try:
            parsed = cast(object, json.loads(stripped))
        except (json.JSONDecodeError, TypeError) as exc:
            raise RuntimeError("muse_output_recovery_invalid_rpc") from exc
        if not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0":
            raise RuntimeError("muse_output_recovery_invalid_rpc")
        payload = cast(dict[str, Any], parsed)
        resp_id = payload.get("id")
        if "method" in payload or isinstance(resp_id, bool) or resp_id != req_id:
            if (late := late_usage_from_frame(payload)) is not None:
                driver.last_late_usage = late
            if callable(buffer_fn):
                _ = buffer_fn(handle, tagged)
            continue
        if payload.get("error") is not None:
            error = payload["error"]
            err_map = cast(Mapping[str, Any], error) if isinstance(error, Mapping) else None
            code = err_map.get("code") if err_map is not None else ""
            message = err_map.get("message") if err_map is not None else error
            raise RuntimeError(f"muse_output_recovery_rpc_error:{code}:{sanitize_error_text(str(message))}")
        if not isinstance(result := payload.get("result"), Mapping):
            raise RuntimeError("muse_output_recovery_missing_result")
        return cast(Mapping[str, Any], result)
    raise RuntimeError("muse_output_recovery_timeout")


def _read_muse_item_output(
    driver: Any, handle: Any, session_id: str, item_id: str, output_ref: Mapping[str, Any], timeout_s: float
) -> bytes:
    if not driver._is_handle_alive(handle):
        raise RuntimeError("muse_output_recovery_handle_dead")
    limit = output_ref.get("byteLen")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        raise RuntimeError("muse_output_recovery_bad_output_ref")
    deadline, offset, total = time.monotonic() + max(timeout_s, 0.0), 0, 0
    seen_offsets: set[int] = set()
    page_chunks: list[bytes] = []
    while True:
        if (remaining := deadline - time.monotonic()) <= 0:
            raise RuntimeError("muse_output_recovery_timeout")
        if offset in seen_offsets:
            raise RuntimeError("muse_output_recovery_no_progress")
        seen_offsets.add(offset)
        request = build_item_read_output_msg(session_id, item_id, output_ref, offset, req_id := driver._allocate_id())
        if not driver._write_handle(handle, request):
            raise RuntimeError("muse_output_recovery_write_failed")
        page, next_offset, eof = parse_item_read_output_page(_wait_read_output_result(driver, handle, req_id, remaining), offset)
        total += len(page)
        if limit is not None and total > limit:
            raise RuntimeError("muse_output_recovery_output_overflow")
        page_chunks.append(page)
        if eof:
            if limit is not None and total != limit:
                raise RuntimeError("muse_output_recovery_bytelen_mismatch")
            return b"".join(page_chunks)
        if next_offset <= offset:
            raise RuntimeError("muse_output_recovery_no_progress")
        offset = next_offset


def recover_truncated_item_output(driver: Any, handle: Any, decoded: DecodedChunk, timeout_s: float) -> DecodedChunk:
    """Recover a truncated ``item/completed`` payload via ``item/readOutput`` before emission."""
    raw: Mapping[str, Any] = decoded.raw
    if raw.get("method") != "item/completed":
        return decoded
    params: Mapping[str, Any] = cast(Mapping[str, Any], raw_p) if isinstance(raw_p := raw.get("params"), Mapping) else {}
    if not isinstance(raw_item := params.get("item"), Mapping):
        return decoded
    item = cast(Mapping[str, Any], raw_item)
    raw_kind = item.get("kind") or item.get("type")
    kind = raw_kind.strip() if isinstance(raw_kind, str) else ""
    if kind and kind not in _RECOVERABLE_ITEM_KINDS:
        return decoded
    if item.get("truncated") is not True and not item.get("outputRef"):
        return decoded
    sid, item_id = str(params.get("sessionId") or ""), str(item.get("itemId") or item.get("id") or "")
    if not sid or not item_id:
        raise RuntimeError("muse_output_recovery_missing_identity")
    if not isinstance(output_ref := item.get("outputRef"), Mapping) or not output_ref:
        raise RuntimeError("muse_output_recovery_missing_output_ref")
    with driver._id_lock:
        entry = getattr(driver, "_emitted_items", {}).pop((sid, item_id), None)
    entry_map = cast(Mapping[str, Any], entry) if isinstance(entry, Mapping) else None
    has_reasoning = entry_map is not None and (bool(entry_map.get("reasoning")) or bool(entry_map.get("held_reasoning"))) and not bool(entry_map.get("text")) and not bool(entry_map.get("held_text"))
    is_reasoning = kind in {"reasoning", "thought"} or item.get("messagePhase") == "commentary" or (bool(decoded.reasoning) and not bool(decoded.text)) or has_reasoning
    field = "reasoning" if is_reasoning else "text"
    raw_prefix = entry_map.get(field) if entry_map is not None else None
    raw_held = entry_map.get(f"held_{field}") if entry_map is not None else None
    prefix = bytes(raw_prefix) if isinstance(raw_prefix, (bytes, bytearray)) else b""
    held = bytes(raw_held) if isinstance(raw_held, (bytes, bytearray)) else b""
    suffix = extract_recovered_suffix(_read_muse_item_output(driver, handle, sid, item_id, cast(Mapping[str, Any], output_ref), timeout_s), prefix, held)
    return replace(decoded, reasoning=suffix) if field == "reasoning" else replace(decoded, text=suffix)
