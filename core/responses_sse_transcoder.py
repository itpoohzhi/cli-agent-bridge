"""Чистый автомат Responses SSE и построчный совместимый Chat-фасад."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from core.passthrough_types import UpstreamBodyTooLarge
from core.responses_output_codec import (
    normalize_responses_usage as normalize_responses_usage,
    response_finish_reason,
    responses_json_to_chat_completion as responses_json_to_chat_completion,
    validate_responses_item,
    validate_responses_response,
)
from core.responses_terminal_reconcile import TerminalLedger, reconcile_terminal


@dataclass(frozen=True, slots=True)
class _Call:
    item_id: str
    output_index: int | None
    call_id: str
    name: str
    streamed: bool = False


@dataclass(frozen=True, slots=True)
class _State:
    model: str = ""
    response_id: str = ""
    created: int = 0
    role_sent: bool = False
    terminal: bool = False
    calls: tuple[_Call, ...] = ()
    ledger: TerminalLedger = TerminalLedger()


def _chunk(
    state: _State, delta: dict[str, Any], finish: str | None = None
) -> dict[str, Any]:
    return {
        "id": state.response_id,
        "object": "chat.completion.chunk",
        "created": state.created,
        "model": state.model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _call_event(
    state: _State, kind: str, event: Mapping[str, Any]
) -> tuple[_State, list[dict[str, Any]]]:
    item = event.get("item") or {}
    item_id = str(event.get("item_id") or item.get("id") or "")
    output_index = event.get("output_index")
    index = next(
        (
            idx
            for idx, call in enumerate(state.calls)
            if (item_id and item_id == call.item_id)
            or (output_index is not None and output_index == call.output_index)
        ),
        None,
    )
    chunks: list[dict[str, Any]] = []
    if index is None:
        if item.get("type") != "function_call":
            return state, chunks
        index = len(state.calls)
        call = _Call(
            item_id,
            output_index,
            str(item.get("call_id") or f"call_{index}"),
            str(item.get("name") or ""),
        )
        state = replace(state, calls=(*state.calls, call))
        chunks.append(
            _chunk(
                state,
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": call.call_id,
                            "type": "function",
                            "function": {"name": call.name, "arguments": ""},
                        }
                    ]
                },
            )
        )
    call = state.calls[index]
    args = (
        event.get("delta")
        if kind.endswith(".delta")
        else item.get("arguments", event.get("arguments"))
    )
    fallback = kind in (
        "response.output_item.done",
        "response.function_call_arguments.done",
    )
    if (
        isinstance(args, str)
        and args
        and (kind.endswith(".delta") or (fallback and not call.streamed))
    ):
        chunks.append(
            _chunk(
                state,
                {"tool_calls": [{"index": index, "function": {"arguments": args}}]},
            )
        )
        calls = list(state.calls)
        calls[index] = replace(call, streamed=True)
        state = replace(state, calls=tuple(calls))
    return state, chunks


def _step(
    state: _State, kind: str, event: Any
) -> tuple[_State, list[dict[str, Any] | str]]:
    """Один переход автомата; состояние неизменно, эффекты описывают Chat-фреймы."""
    if state.terminal:
        return state, []
    if not isinstance(event, Mapping):
        raise ValueError("Responses event must be an object")
    raw_response = event.get("response")
    response = validate_responses_response({} if raw_response is None else raw_response)
    if event.get("item") is not None:
        validate_responses_item(event["item"])
    state = replace(
        state,
        response_id=response.get("id") or state.response_id,
        model=response.get("model") or state.model,
        created=response.get("created_at", state.created),
    )
    chunks: list[dict[str, Any] | str] = []
    state = replace(state, ledger=state.ledger.observe(kind, event, state.calls))
    if kind == "response.created":
        pass
    elif kind in (
        "response.reasoning_text.delta",
        "response.reasoning_summary_text.delta",
        "response.output_text.delta",
    ):
        key = "content" if kind == "response.output_text.delta" else "reasoning_content"
        chunks.append(_chunk(state, {key: event.get("delta", "")}))
    elif kind in (
        "response.output_item.added",
        "response.output_item.done",
        "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
    ):
        state, call_chunks = _call_event(state, kind, event)
        chunks.extend(call_chunks)
    elif kind in ("response.completed", "response.incomplete"):
        response = dict(response)
        if kind == "response.incomplete":
            response["status"] = "incomplete"
        state, extra = reconcile_terminal(state, response, _chunk, _Call)
        chunks.extend(extra)
        has_calls = bool(state.calls) or any(
            item.get("type") == "function_call" for item in response.get("output") or []
        )
        chunk = _chunk(state, {}, response_finish_reason(response, has_calls))
        if isinstance(response.get("usage"), Mapping):
            chunk["usage"] = normalize_responses_usage(response["usage"])
        chunks.extend((chunk, "[DONE]"))
        state = replace(state, terminal=True)
    elif kind in ("response.failed", "error"):
        error = response.get("error") or event.get("error") or event
        if not isinstance(error, Mapping):
            error = {"message": str(error)}
        chunks.extend(
            (
                {
                    "error": {
                        "message": error.get("message") or "upstream response failed",
                        "type": error.get("type") or "upstream_error",
                        "code": error.get("code") or "upstream_error",
                    }
                },
                "[DONE]",
            )
        )
        state = replace(state, terminal=True)
    if not state.role_sent and chunks and "error" not in chunks[0]:
        chunks.insert(0, _chunk(state, {"role": "assistant"}))
        state = replace(state, role_sent=True)
    return state, chunks


class ResponsesSseTranscoder:
    """Владеет неизменяемым состоянием одного потока Responses."""

    def __init__(self, default_model: str = "") -> None:
        self._state = _State(model=default_model)

    def transcode(self, kind: str, event: Any) -> list[bytes]:
        """Возвращает последовательность полных строк SSE без выполнения I/O."""
        try:
            self._state, chunks = _step(self._state, kind, event)
        except ValueError as exc:
            self._state = replace(self._state, terminal=True)
            chunks = [
                {
                    "error": {
                        "message": str(exc),
                        "type": "server_error",
                        "code": "upstream_invalid_response",
                    }
                },
                "[DONE]",
            ]
        lines: list[bytes] = []
        for chunk in chunks:
            value = (
                chunk
                if isinstance(chunk, str)
                else json.dumps(chunk, ensure_ascii=False)
            )
            lines.extend((("data: " + value + "\n").encode("utf-8"), b"\n"))
        return lines


class ResponsesSseLineReader:
    """Адаптирует внешний readline; deque содержит только строки одного события."""

    def __init__(
        self, raw_readline: Callable[[int], bytes], default_model: str = ""
    ) -> None:
        self._raw_readline = raw_readline
        self._transcoder = ResponsesSseTranscoder(default_model)
        self._pending: deque[bytes] = deque()
        self._data: list[bytes] = []
        self._event_name = ""
        self._frame_bytes = 0

    def readline(self, limit: int = -1) -> bytes:
        """Читает по одной строке; EOF никогда не превращается в успешный [DONE]."""
        while not self._pending:
            line = self._raw_readline(limit)
            if not line:
                return b""
            self._frame_bytes += len(line)
            if limit > 0 and (len(line) >= limit or self._frame_bytes > limit * 2):
                raise UpstreamBodyTooLarge("responses_sse_event")
            text = line.rstrip(b"\r\n")
            if text:
                if text.startswith(b"data:"):
                    value = text[5:]
                    self._data.append(value[1:] if value.startswith(b" ") else value)
                elif text.startswith(b"event:"):
                    self._event_name = (
                        text[6:].strip().decode("utf-8", errors="replace")
                    )
                # Каждая исходная строка отдаёт управление внешнему watchdog.
                return b": responses keepalive\n"
            data, name = b"\n".join(self._data), self._event_name
            self._data, self._event_name, self._frame_bytes = [], "", 0
            if not data or data == b"[DONE]":
                return b"\n"
            try:
                event = json.loads(data)
            except (ValueError, UnicodeError):
                return b"\n"
            if not isinstance(event, Mapping):
                return b"\n"
            kind = str(event.get("type") or name)
            self._pending.extend(
                self._transcoder.transcode(kind, event)
            )
            if not self._pending:
                return b"\n"
        return self._pending.popleft()
