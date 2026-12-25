"""Attempt-local control buffering and request-global semantic commit boundary."""

from __future__ import annotations

import json
import os
from typing import Protocol, cast, final

from core.backend_adapter import TurnResult
from core.passthrough_client_gone import is_latched_client_gone, latch_client_gone, should_suppress_empty_result
from core.refusal_error_view import MAX_REFUSAL_BODY_PARSE_BYTES
from core.refusal_policy import UpstreamStreamRefusal
from core.request_retry_orchestrator import RetryFailure
from core.request_retry_scope import RequestRetryScope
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


class _SinkPort(Protocol):
    def start(self, status: int, headers: list[tuple[str, str]]) -> object: ...
    def write(self, data: bytes) -> object: ...


@final
class RequestAttemptSink:
    """Keep one downstream stream across attempts; suppress empty terminal success."""

    def __init__(self, inner: object, scope: RequestRetryScope) -> None:
        self.inner, self.scope = cast(_SinkPort, inner), scope
        self.headers: tuple[int, list[tuple[str, str]]] | None = None
        self.pending = bytearray()
        self.streaming = False
        self.semantic = False
        self.accepts_presend_errors = bool(
            cast(object, getattr(inner, "accepts_presend_errors", False))
        )
        self._scan_buf: bytearray = bytearray()
        self._scan_overflow: bool = False
        self._scan_overflow_cr = False
        self._scan_max_frame_bytes = _max_scan_frame_bytes()
        self._forward_frames = False
        reset = cast(object, getattr(scope, "begin_attempt", None))
        if callable(reset):
            _ = reset()

    def __getattr__(self, name: str) -> object:
        return cast(object, getattr(self.inner, name))

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.headers = status, headers
        self.streaming = (
            "text/event-stream"
            in dict((k.lower(), v) for k, v in headers).get("content-type", "").lower()
        )
        if status >= 400:
            self.scope.commit()  # unclassified error already escaped transport handling
        if self.semantic or self.scope.content_committed:
            self._start()

    def _start(self) -> None:
        if self.headers is not None:
            if not self.scope.headers_committed:
                _ = self.inner.start(*self.headers)
                self.scope.headers_committed = True
                handler = cast(object, getattr(self.inner, "_handler", None))
                if handler is not None:
                    setattr(handler, "_headers_already_sent", True)
            self.headers = None

    def _flush(self) -> None:
        self._start()
        if self.pending:
            data = bytes(self.pending)
            self.pending.clear()
            _ = self.inner.write(data)

    def write(self, data: bytes) -> None:
        if self.streaming:
            self._forward_frames = True
            try:
                self._stream_failure(data)
            finally:
                self._forward_frames = False
        else:
            try:
                normalized = json.dumps(json.loads(data)).encode()
            except (ValueError, UnicodeError):
                normalized = data
            self.scope.observe(b"data: " + normalized + b"\n\n", delivered=False)
            self._deliver(data)

    def _deliver(self, data: bytes) -> None:
        self.semantic |= self.scope.content_committed
        if self.semantic:
            self._flush()
            _ = self.inner.write(data)
        else:
            self.pending.extend(data)
            if len(self.pending) > MAX_TURN_TEXT_BYTES:
                self.scope.commit()
                self.semantic = True
                self._flush()

    def _accept_frame(self, frame: bytes) -> None:
        if not self.scope.content_committed:
            self._raise_on_stream_error(frame)
        if not self._forward_frames:
            return
        self.scope.observe(frame, delivered=False)
        if frame.strip() in (b": keepalive", b": ping"):
            self._start()
            _ = self.inner.write(frame + b"\n\n")
        else:
            self._deliver(frame + b"\n\n")

    def _raise_on_stream_error(self, frame: bytes) -> None:
        """Поднимает UpstreamStreamRefusal, если кадр несёт незакоммиченный error-узел."""
        raw_payload = _sse_frame_payload(frame)
        if raw_payload is None:
            return
        if b'"error"' not in raw_payload and b"\\u" not in raw_payload:
            return
        try:
            obj = cast(object, json.loads(raw_payload))
        except (ValueError, UnicodeError):
            return
        if not isinstance(obj, dict):
            return
        err_node = cast(dict[str, object], obj).get("error")
        if not err_node:
            return
        err_map = (
            cast(dict[str, object], err_node) if isinstance(err_node, dict) else {}
        )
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
        """Bounded linear SSE scan; preserve split LF/CRLF boundaries."""
        if self.scope.content_committed and not self._forward_frames:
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
        if self._forward_frames:
            size = len(data) if end < 0 else max(0, end + 2 - len(self._scan_buf))
            self._deliver(data[:size])
        self._scan_buf.clear()
        if end < 0:
            self._retain_scan_boundary(boundary)
            return b""
        self._scan_overflow = False
        return boundary[end + 2 :]

    def _retain_scan_boundary(self, data: bytes | bytearray) -> None:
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
                    self._accept_frame(bytes(self._scan_buf[frame_start:end]))
                elif self._forward_frames:
                    self.scope.commit()
                    self._deliver(bytes(self._scan_buf[frame_start:start]))
                search_from = start
        finally:
            del self._scan_buf[:start]
        if (
            len(self._scan_buf) - _partial_delim_len(self._scan_buf)
            > self._scan_max_frame_bytes
        ):
            self._scan_overflow = True
            if self._forward_frames:
                self.scope.commit()
                self._deliver(bytes(self._scan_buf))
            self._retain_scan_boundary(self._scan_buf)

    def _drain_scan_tail(self) -> None:
        """Parse an EOF frame only when it fits the uncommitted scanner window."""
        if (
            (self.scope.content_committed and not self._forward_frames)
            or self._scan_overflow
            or not self._scan_buf
        ):
            self._scan_tail = b""
            return
        frame = bytes(self._scan_buf)
        self._scan_tail = b""
        if len(frame) - _partial_delim_len(frame) > self._scan_max_frame_bytes:
            return
        self._accept_frame(frame)

    def finish(self) -> None:
        self._forward_frames = self.streaming
        try:
            self._drain_scan_tail()
        finally:
            self._forward_frames = False
        if not self.scope.content_committed and should_suppress_empty_result(self):
            return
        if self.scope.flags.empty_result_detection_enabled and not self.scope.content_committed and self.scope.replay_safe and self.scope.result() is BridgeResult.EMPTY_RESULT:
            raise RetryFailure("empty_result")
        try:
            self._flush()
        except Exception:
            if is_latched_client_gone(self):
                latch_client_gone(self)
            raise


def note_native_frame(handler: object, data: str) -> None:
    scope = cast(object, getattr(handler, "_request_retry_scope", None))
    if isinstance(scope, RequestRetryScope):
        scope.headers_committed = True
        scope.observe(data.encode())


def native_result(handler: object, result: TurnResult) -> None:
    scope = cast(object, getattr(handler, "_request_retry_scope", None))
    if not isinstance(scope, RequestRetryScope) or not scope.flags.empty_result_detection_enabled:
        return
    if scope.content_committed or not scope.replay_safe:
        return
    if result.text or result.reasoning or result.tool_calls:
        return
    if result.state not in ("done", "completed"):
        return
    from core.stdio_resident.runtime_types import ResidentStreamError
    from core.stdio_resident.turn_error_sse import ResidentTurnError, build_turn_error

    raise ResidentTurnError(
        build_turn_error(ResidentStreamError("empty_result", code="empty_result"))
    )
