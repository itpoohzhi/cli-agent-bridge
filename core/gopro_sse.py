"""Инкрементальный SSE-парсер и чистый транскодер GoPro v2 в OpenAI."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, cast, final

from core.gopro_errors import (
    GoProErrorMapping,
    GoProUpstreamError,
    is_censor_marker,
    map_transport_failure,
    map_upstream_status,
    openai_error_sse,
    response_body_too_large,
    upstream_invalid_response,
    upstream_response_filter,
)
from core.gopro_limits import GoProLimits
from core.gopro_premature_length import FrameSignalBuffer, normalized_text_fields
from core.gopro_sse_messages import as_int as _integer, as_list as _list, as_mapping as _mapping, as_text as _text, extract_messages_delta
from core.gopro_sse_helpers import iter_gopro_chunks, tool_deltas
from core.gopro_usage import normalize_gopro_usage

__all__ = ["GoProStreamTranscoder", "SSEFrame", "SSEFrameParser", "iter_gopro_chunks"]
_DONE: Final[str] = "data: [DONE]\n\n"
_MESSAGE: Final[str] = "message"


def _sse(payload: Mapping[str, object]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


@dataclass(frozen=True, slots=True)
class SSEFrame:
    event: str
    data: str


@final
class SSEFrameParser:
    """Парсит LF/CRLF/CR; каждая пустая строка сбрасывает current_event."""

    def __init__(self) -> None:
        self.current_event: str = ""
        self._buffer: bytes = b""
        self._data_lines: list[str] = []

    def feed(self, chunk: bytes) -> list[SSEFrame]:
        self._buffer += chunk
        return self._parse(final=False)

    def close(self) -> list[SSEFrame]:
        frames = self._parse(final=True)
        if self._buffer:
            self._consume_line(self._buffer.decode("utf-8"), frames)
            self._buffer = b""
        self._dispatch(frames)
        return frames

    def _parse(self, *, final: bool) -> list[SSEFrame]:
        frames: list[SSEFrame] = []
        while self._buffer:
            positions = [p for p in (self._buffer.find(b"\r"), self._buffer.find(b"\n")) if p >= int()]
            if not positions:
                break
            pos = min(positions)
            cr = self._buffer[pos : pos + 1] == b"\r"
            if cr and pos + 1 == len(self._buffer) and not final:
                break
            width = 2 if cr and self._buffer[pos + 1 : pos + 2] == b"\n" else 1
            line, self._buffer = self._buffer[:pos], self._buffer[pos + width :]
            self._consume_line(line.decode("utf-8"), frames)
        return frames

    def _consume_line(self, line: str, frames: list[SSEFrame]) -> None:
        if not line:
            self._dispatch(frames)
        elif not line.startswith(":"):
            field, separator, value = line.partition(":")
            if separator and value.startswith(" "):
                value = value[1:]
            if field == "event":
                self.current_event = value
            elif field == "data":
                self._data_lines.append(value)

    def _dispatch(self, frames: list[SSEFrame]) -> None:
        if self._data_lines:
            frames.append(SSEFrame(self.current_event or _MESSAGE, "\n".join(self._data_lines)))
        self.current_event = ""
        self._data_lines.clear()


@final
class GoProStreamTranscoder(FrameSignalBuffer):
    """Переводит delta/done/completed в OpenAI; ошибки завершаются без stop."""

    def __init__(
        self,
        canonical_model: str,
        *,
        include_usage: bool = False,
        limits: GoProLimits | None = None,
        request_id: str = "",
        input_includes_cache: bool = False,
        observe_frames: bool = False,
    ) -> None:
        self._model, self._include_usage = canonical_model, include_usage
        self._limits, self._request_id = limits, request_id
        self._parser: SSEFrameParser = SSEFrameParser()
        self._closed, self._started = False, False
        self._observed_bytes, self._created = int(), int()
        self._upstream_id, self._state_id = "", ""
        self._usage: dict[str, object] | None = None
        self._pending_finish = False
        self._input_includes_cache = input_includes_cache
        self._next_tool_index: int = int()
        super().__init__(observe_frames)

    @property
    def usage(self) -> dict[str, object] | None:
        return dict(self._usage) if self._usage is not None else None

    def feed(self, chunk: bytes) -> list[str]:
        if self._closed:
            return []
        self._observed_bytes += len(chunk)
        limits = self._limits
        if limits is not None and self._observed_bytes > limits.max_response_bytes:
            return self._fail(response_body_too_large(self._observed_bytes, limits.max_response_bytes))
        try:
            return self._render(self._parser.feed(chunk))
        except Exception as error:
            return self._failure(error)

    def close(self) -> list[str]:
        if self._closed:
            return []
        try:
            output = self._render(self._parser.close())
        except Exception as error:
            return self._failure(error)
        if self._pending_finish and not self._closed:
            self._closed = True
            output.append(self._record(_DONE))
        if not self._closed:
            output.extend(self._fail(upstream_invalid_response("Upstream SSE stream truncated before completion")))
        return output

    def finish(self) -> list[str]:
        return self.close()

    def _render(self, frames: list[SSEFrame]) -> list[str]:
        output: list[str] = []
        for frame in frames:
            if self._closed:
                break
            try:
                output.extend(self._frame(frame))
            except Exception as error:
                output.extend(self._failure(error))
        return output

    def _parse_event(self, frame: SSEFrame) -> tuple[str, Mapping[str, object]]:
        payload = _mapping(cast("object", json.loads(frame.data)))
        if payload is None:
            raise GoProUpstreamError(upstream_invalid_response("SSE data is not object"))
        self._upstream_id = self._upstream_id or _text(payload.get("id"))
        created = _integer(payload.get("created"))
        if created is None:
            created = _integer(payload.get("created_at"))
        if created is not None:
            self._created = created
        self._state_id = _text(payload.get("tools_state_id")).strip() or _text(payload.get("tool_state_id")).strip() or self._state_id
        kind = frame.event if frame.event != _MESSAGE else (_text(payload.get("object")) or _text(payload.get("type")) or _MESSAGE)
        self._raise_if_error(kind, payload)
        return kind, payload

    def _extract_step(self, kind: str, payload: Mapping[str, object]) -> tuple[Mapping[str, object] | None, str, bool]:
        choice = self._choice(payload)
        delta = self._resolve_delta(kind, payload, choice)
        finish = self._finish_reason(payload, choice, delta)
        if is_censor_marker(kind) or is_censor_marker(finish):
            raise GoProUpstreamError(upstream_response_filter(finish or kind))
        terminal = kind.endswith((".done", ".completed")) or bool(finish)
        if delta is None and not terminal:
            raise GoProUpstreamError(upstream_invalid_response("unrecognized SSE event"))
        return delta, finish, terminal

    def _frame(self, frame: SSEFrame) -> list[str]:
        if frame.data.strip() == "[DONE]":
            self._closed = True
            return [self._record(_DONE)]
        kind, payload = self._parse_event(frame)
        self._usage = normalize_gopro_usage(payload.get("usage"), input_includes_cache=self._input_includes_cache) or self._usage
        if self._signals is not None and (raw_usage := _mapping(payload.get("usage"))) is not None:
            self.guard_usage = {"completion_tokens": raw_usage.get("completion_tokens", raw_usage.get("output_tokens"))}
        if self._pending_finish and payload.get("choices") == [] and self._usage is not None:
            return self._usage_frames(payload)
        delta, finish, terminal = self._extract_step(kind, payload)
        out = [r] if (delta is not None and (r := self._delta(delta, payload))) else []
        return out + (self._finish_frames(finish or "stop", payload, defer=not kind.endswith((".done", ".completed"))) if terminal else [])

    @staticmethod
    def _raise_if_error(kind: str, payload: Mapping[str, object]) -> None:
        error = _mapping(payload.get("error"))
        if error is None and kind != "error":
            return
        src = error if error is not None else payload
        code, detail, status = (_text(src.get("code")), _text(src.get("message")), _integer(src.get("status")))
        if is_censor_marker(code) or is_censor_marker(detail):
            raise GoProUpstreamError(upstream_response_filter(code or detail))
        raise GoProUpstreamError(upstream_invalid_response(detail or code) if status is None else map_upstream_status(status, detail=detail or code))

    @staticmethod
    def _resolve_delta(kind: str, payload: Mapping[str, object], choice: Mapping[str, object] | None) -> Mapping[str, object] | None:
        if (delta := _mapping(payload.get("delta"))) is not None:
            return delta
        if (msgs := extract_messages_delta(payload.get("messages"))) is not None:
            return msgs
        if choice is not None and (c := _mapping(choice.get("delta")) or _mapping(choice.get("message"))) is not None:
            return c
        if (msg := _mapping(payload.get("message"))) is not None:
            return _mapping(msg.get("delta")) or msg
        return payload if kind == "response.message.delta" else None

    @staticmethod
    def _finish_reason(payload: Mapping[str, object], choice: Mapping[str, object] | None, delta: Mapping[str, object] | None) -> str:
        reason = next((r for s in (payload, choice, delta) if s is not None and (r := _text(s.get("finish_reason")))), "")
        return "tool_calls" if reason == "function_call" else reason

    def _finish_frames(self, finish: str, payload: Mapping[str, object], *, defer: bool) -> list[str]:
        output = [self._record(_sse(self._chunk({}, finish, payload)), finish=finish)]
        if self._usage is None and defer:
            self._pending_finish = True
            return output
        self._closed = True
        return output + self._usage_frames(payload) + [self._record(_DONE)]

    def _usage_frames(self, payload: Mapping[str, object]) -> list[str]:
        if not self._include_usage or self._usage is None:
            return []
        chunk = self._chunk({}, None, payload)
        chunk.update({"choices": [], "usage": self._usage})
        return [self._record(_sse(chunk))]

    @staticmethod
    def _choice(payload: Mapping[str, object]) -> Mapping[str, object] | None:
        return next((c for i in _list(payload.get("choices")) if (c := _mapping(i)) is not None), None)

    def _delta(self, source: Mapping[str, object], payload: Mapping[str, object]) -> str:
        delta = normalized_text_fields(source)
        tools, self._next_tool_index = tool_deltas(source.get("tool_calls"), self._next_tool_index)
        if tools:
            delta["tool_calls"] = tools
        role = _text(source.get("role"))
        if role or (not self._started and delta):
            delta["role"] = role or "assistant"
        self._state_id = _text(source.get("tools_state_id")).strip() or _text(source.get("tool_state_id")).strip() or self._state_id
        if not delta:
            return ""
        self._started = True
        return self._record(
            _sse(self._chunk(delta, None, payload)), content=bool(delta.get("content")), tools=bool(tools), chars=len(str(delta.get("reasoning_content", "")))
        )

    def _chunk(self, delta: dict[str, object], finish: str | None, payload: Mapping[str, object]) -> dict[str, object]:
        choice = self._choice(payload)
        idx = _integer(choice.get("index")) if choice is not None else None
        chunk: dict[str, object] = {
            "id": self._upstream_id or ("chatcmpl-" + (self._request_id or self._model)),
            "object": "chat.completion.chunk",
            "created": self._created,
            "model": self._model,
            "choices": [{"index": idx if idx is not None else int(), "delta": delta, "finish_reason": finish}],
        }
        if self._state_id:
            chunk["tools_state_id"] = self._state_id
        return chunk

    def _failure(self, error: Exception) -> list[str]:
        m = (
            error.mapping
            if isinstance(error, GoProUpstreamError)
            else upstream_invalid_response(str(error))
            if isinstance(error, ValueError)
            else map_transport_failure(error)
        )
        return self._fail(m)

    def _fail(self, mapping: GoProErrorMapping) -> list[str]:
        self._closed = True
        return [self._record(openai_error_sse(mapping), error=True)]
