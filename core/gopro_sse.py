"""Инкрементальный SSE-парсер и чистый транскодер GoPro v2 в OpenAI."""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Final, cast, final

from core.gopro_errors import (
    GoProErrorMapping, GoProUpstreamError, is_censor_marker, map_transport_failure,
    map_upstream_status, openai_error_sse, response_body_too_large,
    upstream_invalid_response, upstream_response_filter,
)
from core.gopro_limits import GoProLimits
from core.gopro_sse_messages import (
    as_int as _integer,
    as_list as _list,
    as_mapping as _mapping,
    as_text as _text,
    extract_messages_delta,
)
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
            cr = self._buffer[pos:pos + 1] == b"\r"
            if cr and pos + 1 == len(self._buffer) and not final:
                break
            width = 2 if cr and self._buffer[pos + 1:pos + 2] == b"\n" else 1
            line, self._buffer = self._buffer[:pos], self._buffer[pos + width:]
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


def iter_gopro_chunks(
    read_chunk: Callable[[int, float], bytes], limits: GoProLimits, *,
    idle_timeout_s: float, clock: Callable[[], float] = time.monotonic,
) -> Iterator[bytes]:
    """Обновляет idle на каждом чтении, соблюдая общий safety cap из SSOT."""
    if idle_timeout_s <= float():
        raise ValueError("idle_timeout_s must be positive")
    started = clock()
    while True:
        remaining = limits.safety_cap_s - (clock() - started)
        try:
            if remaining <= float():
                raise TimeoutError("Upstream SSE safety cap exceeded")
            chunk = read_chunk(limits.read_chunk_bytes, min(idle_timeout_s, remaining))
        except TimeoutError as error:
            raise GoProUpstreamError(map_transport_failure(error)) from error
        if not chunk:
            return
        yield chunk


@final
class GoProStreamTranscoder:
    """Переводит delta/done/completed в OpenAI; ошибки завершаются без stop."""

    def __init__(self, canonical_model: str, *, include_usage: bool = False,
                 limits: GoProLimits | None = None, request_id: str = "") -> None:
        self._model, self._include_usage = canonical_model, include_usage
        self._limits, self._request_id = limits, request_id
        self._parser: SSEFrameParser = SSEFrameParser()
        self._closed, self._started = False, False
        self._observed_bytes, self._created = int(), int()
        self._upstream_id, self._state_id = "", ""
        self._usage: dict[str, object] | None = None
        self._next_tool_index: int = int()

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
            return [_DONE]
        kind, payload = self._parse_event(frame)
        delta, finish, terminal = self._extract_step(kind, payload)
        self._usage = normalize_gopro_usage(payload.get("usage")) or self._usage
        out = [r] if (delta is not None and (r := self._delta(delta, payload))) else []
        return out + (self._finish_frames(finish or "stop", payload) if terminal else [])

    @staticmethod
    def _raise_if_error(kind: str, payload: Mapping[str, object]) -> None:
        error = _mapping(payload.get("error"))
        if error is None and kind != "error":
            return
        src = error if error is not None else payload
        code, detail, status = _text(src.get("code")), _text(src.get("message")), _integer(src.get("status"))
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

    def _finish_frames(self, finish: str, payload: Mapping[str, object]) -> list[str]:
        output = [_sse(self._chunk({}, finish, payload))]
        if self._include_usage and self._usage is not None:
            u = self._chunk({}, None, payload)
            u.update({"choices": [], "usage": self._usage})
            output.append(_sse(u))
        self._closed = True
        return output + [_DONE]

    @staticmethod
    def _choice(payload: Mapping[str, object]) -> Mapping[str, object] | None:
        return next((c for i in _list(payload.get("choices")) if (c := _mapping(i)) is not None), None)

    def _tool_deltas(self, raw: object) -> list[object]:
        """Назначает сквозные индексы, сохраняя явные индексы фрагментов."""
        tools: list[object] = []
        for item in _list(raw):
            if (call := _mapping(item)) is None:
                continue
            fn = _mapping(call.get("function")) or call
            args = fn.get("arguments")
            args_text = args if isinstance(args, str) else "" if args is None else json.dumps(args, ensure_ascii=False)
            idx = _integer(call.get("index"))
            idx = self._next_tool_index if idx is None else idx
            self._next_tool_index = max(self._next_tool_index, idx + int(True))
            tools.append({"index": idx, "id": _text(call.get("id")), "type": "function",
                          "function": {"name": _text(fn.get("name")), "arguments": args_text}})
        return tools

    @staticmethod
    def _text_fields(source: Mapping[str, object]) -> dict[str, object]:
        delta: dict[str, object] = {k: v for k in ("content", "reasoning_content") if isinstance(v := source.get(k), str)}
        if "reasoning_content" not in delta and isinstance(source.get("reasoning"), str):
            delta["reasoning_content"] = source["reasoning"]
        return delta

    def _delta(self, source: Mapping[str, object], payload: Mapping[str, object]) -> str:
        delta = self._text_fields(source)
        if tools := self._tool_deltas(source.get("tool_calls")):
            delta["tool_calls"] = tools
        role = _text(source.get("role"))
        if role or (not self._started and delta):
            delta["role"] = role or "assistant"
        self._state_id = _text(source.get("tools_state_id")).strip() or _text(source.get("tool_state_id")).strip() or self._state_id
        if not delta:
            return ""
        self._started = True
        return _sse(self._chunk(delta, None, payload))

    def _chunk(self, delta: dict[str, object], finish: str | None, payload: Mapping[str, object]) -> dict[str, object]:
        choice = self._choice(payload)
        idx = _integer(choice.get("index")) if choice is not None else None
        chunk: dict[str, object] = {
            "id": self._upstream_id or ("chatcmpl-" + (self._request_id or self._model)),
            "object": "chat.completion.chunk", "created": self._created, "model": self._model,
            "choices": [{"index": idx if idx is not None else int(), "delta": delta, "finish_reason": finish}]}
        if self._state_id:
            chunk["tools_state_id"] = self._state_id
        return chunk

    def _failure(self, error: Exception) -> list[str]:
        m = error.mapping if isinstance(error, GoProUpstreamError) else upstream_invalid_response(str(error)) if isinstance(error, ValueError) else map_transport_failure(error)
        return self._fail(m)

    def _fail(self, mapping: GoProErrorMapping) -> list[str]:
        self._closed = True
        return [openai_error_sse(mapping)]
