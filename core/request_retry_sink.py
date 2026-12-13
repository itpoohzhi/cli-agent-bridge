"""Attempt-local control buffering and request-global semantic commit boundary."""
from __future__ import annotations

import json
import os
from typing import Any

from core.refusal_error_view import MAX_REFUSAL_BODY_PARSE_BYTES
from core.refusal_policy import UpstreamStreamRefusal
from core.request_retry_orchestrator import RetryFailure
from core.request_retry_scope import RequestRetryScope, semantic_frame
from core.turn_session_manager import MAX_TURN_TEXT_BYTES
from core.v2_attempt import BridgeResult


def _sse_frame_payload(frame: bytes) -> bytes | None:
    """Извлекает объединённый payload из строк data: одного SSE-кадра."""
    data_lines: list[bytes] = []
    for line in frame.splitlines():
        if not line.startswith(b"data:"):
            continue
        data_lines.append(line[6:] if line.startswith(b"data: ") else line[5:])
    return b"\n".join(data_lines) if data_lines else None


def _max_scan_frame_bytes() -> int:
    """Resolve the scanner frame limit from env with the refusal parser SSOT fallback."""
    try:
        value = int(os.environ.get("BRIDGE_SSE_SCAN_MAX_FRAME_BYTES", ""))
    except ValueError:
        return MAX_REFUSAL_BODY_PARSE_BYTES
    return value if value > 0 else MAX_REFUSAL_BODY_PARSE_BYTES


def _partial_delim_len(buf: bytearray | bytes) -> int:
    """Exclude an incomplete LF/CRLF delimiter from the frame byte limit."""
    if buf.endswith(b"\n\r"):
        return 2
    return 1 if buf.endswith((b"\n", b"\r")) else 0


class RequestAttemptSink:
    """Keep one downstream stream across attempts; suppress empty terminal success."""

    def __init__(self, inner: Any, scope: RequestRetryScope) -> None:
        self.inner, self.scope = inner, scope
        self.headers: tuple[int, list[tuple[str, str]]] | None = None
        self.pending = bytearray()
        self.streaming = False
        self.semantic = False
        self.accepts_presend_errors = bool(getattr(inner, "accepts_presend_errors", False))
        self._scan_buf: bytearray = bytearray()
        self._scan_overflow: bool = False
        self._scan_overflow_cr = False
        self._scan_max_frame_bytes = _max_scan_frame_bytes()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.headers = status, headers
        self.streaming = "text/event-stream" in dict((k.lower(), v) for k, v in headers).get("content-type", "").lower()
        if status >= 400:
            self.scope.commit()  # unclassified error already escaped transport handling
        if self.semantic or self.scope.content_committed:
            self._start()

    def _start(self) -> None:
        if self.headers is not None:
            if not self.scope.headers_committed:
                self.inner.start(*self.headers)
                self.scope.headers_committed = True
                handler = getattr(self.inner, "_handler", None)
                if handler is not None:
                    handler._headers_already_sent = True
            self.headers = None

    def _flush(self) -> None:
        self._start()
        if self.pending:
            data = bytes(self.pending)
            self.pending.clear()
            self.inner.write(data)

    def write(self, data: bytes) -> None:
        if self.streaming and data.strip() in (b": keepalive", b": ping"):
            self._start()
            self.scope.tracker.mark_keepalive()
            self.inner.write(data)
            return
        if self.streaming:
            semantic = semantic_frame(data)
            self._stream_failure(data)
        else:
            semantic = self._json_semantic(data)
        if semantic:
            self.semantic = True
            self.scope.commit()  # BEFORE any downstream write, including a failed one
        if self.semantic or self.scope.content_committed:
            self._flush()
            self.inner.write(data)
        else:
            self.pending.extend(data)
            if len(self.pending) > MAX_TURN_TEXT_BYTES:
                self.scope.commit()
                self._flush()

    def _raise_on_stream_error(self, frame: bytes) -> None:
        """Поднимает UpstreamStreamRefusal, если кадр несёт незакоммиченный error-узел."""
        raw_payload = _sse_frame_payload(frame)
        if raw_payload is None:
            return
        if b'"error"' not in raw_payload and b"\\u" not in raw_payload:
            return
        try:
            obj = json.loads(raw_payload)
        except (ValueError, UnicodeError):
            return
        if not isinstance(obj, dict):
            return
        err_node = obj.get("error")
        if not err_node:
            return
        # Безопасно извлекаем код и тип ошибки только если error представлен словарём.
        err_map: dict[Any, Any] = err_node if isinstance(err_node, dict) else {}
        raw_code, raw_type = err_map.get("code"), err_map.get("type")
        error_code = raw_code.strip() if isinstance(raw_code, str) else ""
        error_type = raw_type.strip() if isinstance(raw_type, str) else ""
        raise UpstreamStreamRefusal(
            502,
            (("Content-Type", "application/json"),),
            json.dumps(obj).encode(),  # Preserve the canonical refusal-body contract.
            error_code=error_code,
            error_type=error_type,
        )

    @property
    def _scan_tail(self) -> bytes:
        return bytes(self._scan_buf)

    @_scan_tail.setter
    def _scan_tail(self, val: bytes) -> None:
        self._scan_buf = bytearray(val)
        self._scan_overflow = False
        self._scan_overflow_cr = False

    def _stream_failure(self, data: bytes) -> None:
        """Scan SSE incrementally in O(N), searching only newly appended bytes.

        BRIDGE_SSE_SCAN_MAX_FRAME_BYTES bounds retained frame memory; oversized
        frames are skipped until their delimiter, retaining one boundary byte.
        CRLF normalization carries a trailing CR across arbitrary chunk boundaries.
        """
        if self.scope.content_committed:
            self._scan_tail = b""
            return
        if not data:
            return
        if self._scan_overflow_cr:
            if not data.startswith(b"\n"):
                self._scan_buf.clear()
            self._scan_overflow_cr = False
        if self._scan_buf.endswith(b"\r") and data.startswith(b"\n"):
            del self._scan_buf[-1:]
        norm = data.replace(b"\r\n", b"\n")
        if self._scan_overflow:
            norm = self._resume_scan(norm)
        self._scan_frames(norm)

    def _resume_scan(self, data: bytes) -> bytes:
        """Discard an oversized frame through its delimiter without accumulating it."""
        boundary = bytes(self._scan_buf) + data
        end = boundary.find(b"\n\n")
        self._scan_buf.clear()
        if end < 0:
            self._retain_scan_boundary(boundary)
            return b""
        self._scan_overflow = False
        return boundary[end + 2:]

    def _retain_scan_boundary(self, data: bytes | bytearray) -> None:
        # A split LF/CRLF delimiter needs one retained LF plus a pending-CR bit.
        self._scan_overflow_cr = data.endswith(b"\n\r")
        tail = data[-1:] if data.endswith((b"\r", b"\n")) else b""
        self._scan_buf[:] = b"\n" if self._scan_overflow_cr else tail

    def _scan_frames(self, data: bytes) -> None:
        prev_len = len(self._scan_buf)
        self._scan_buf.extend(data)
        start, search_from = 0, max(0, prev_len - 1)
        try:
            while (end := self._scan_buf.find(b"\n\n", search_from)) >= 0:
                frame_start, start = start, end + 2
                if end - frame_start <= self._scan_max_frame_bytes:
                    self._raise_on_stream_error(bytes(self._scan_buf[frame_start:end]))
                search_from = start
        finally:
            del self._scan_buf[:start]
        if len(self._scan_buf) - _partial_delim_len(self._scan_buf) > self._scan_max_frame_bytes:
            self._scan_overflow = True
            self._retain_scan_boundary(self._scan_buf)

    def _drain_scan_tail(self) -> None:
        """Parse an EOF frame only when it fits the uncommitted scanner window."""
        if self.scope.content_committed or self._scan_overflow or not self._scan_buf:
            self._scan_tail = b""
            return
        frame = bytes(self._scan_buf)
        self._scan_tail = b""
        if len(frame) - _partial_delim_len(frame) > self._scan_max_frame_bytes:
            return
        self._raise_on_stream_error(frame)

    def _json_semantic(self, data: bytes) -> bool:
        try:
            return semantic_frame(b"data: " + json.dumps(json.loads(data)).encode() + b"\n\n")
        except (ValueError, UnicodeError):
            return True

    def finish(self) -> None:
        self._drain_scan_tail()
        if self.scope.flags.empty_result_detection_enabled and self.scope.result() is BridgeResult.EMPTY_RESULT:
            raise RetryFailure("empty_result")
        self._flush()


def note_native_frame(handler: Any, data: str) -> None:
    scope = getattr(handler, "_request_retry_scope", None)
    if isinstance(scope, RequestRetryScope):
        scope.headers_committed = True
        scope.observe(data.encode())


def native_result(handler: Any, result: Any) -> None:
    """Semantic result classification is independent of provider usage counters."""
    scope = getattr(handler, "_request_retry_scope", None)
    if not isinstance(scope, RequestRetryScope) or not scope.flags.empty_result_detection_enabled:
        return
    if result.text or result.reasoning or result.tool_calls:
        return
    if result.state not in ("done", "completed"):
        return
    from core.stdio_resident.runtime_types import ResidentStreamError
    from core.stdio_resident.turn_error_sse import ResidentTurnError, build_turn_error
    raise ResidentTurnError(build_turn_error(ResidentStreamError("empty_result", code="empty_result")))
