"""Attempt-local control buffering and request-global semantic commit boundary."""
from __future__ import annotations

import json
from typing import Any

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


class RequestAttemptSink:
    """Keep one downstream stream across attempts; suppress empty terminal success."""

    def __init__(self, inner: Any, scope: RequestRetryScope) -> None:
        self.inner, self.scope = inner, scope
        self.headers: tuple[int, list[tuple[str, str]]] | None = None
        self.pending = bytearray()
        self.streaming = False
        self.semantic = False
        self.accepts_presend_errors = bool(getattr(inner, "accepts_presend_errors", False))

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

    def _stream_failure(self, data: bytes) -> None:
        """Перехватывает некоммитнутый SSE-кадр с ошибкой и поднимает UpstreamStreamRefusal."""
        if self.scope.content_committed:
            return
        for frame in data.replace(b"\r\n", b"\n").split(b"\n\n"):
            raw_payload = _sse_frame_payload(frame)
            if raw_payload is None or raw_payload.strip() == b"[DONE]":
                continue
            try:
                obj = json.loads(raw_payload)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(obj, dict):
                continue
            err_node = obj.get("error")
            if not err_node:
                continue
            # Безопасно извлекаем код и тип ошибки только если error представлен словарём.
            raw_code = err_node.get("code") if isinstance(err_node, dict) else None
            raw_type = err_node.get("type") if isinstance(err_node, dict) else None
            error_code = raw_code.strip() if isinstance(raw_code, str) else ""
            error_type = raw_type.strip() if isinstance(raw_type, str) else ""
            raise UpstreamStreamRefusal(
                502,
                (("Content-Type", "application/json"),),
                json.dumps(obj).encode(),
                error_code=error_code,
                error_type=error_type,
            )

    def _json_semantic(self, data: bytes) -> bool:
        try:
            return semantic_frame(b"data: " + json.dumps(json.loads(data)).encode() + b"\n\n")
        except (ValueError, UnicodeError):
            return True

    def finish(self) -> None:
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
