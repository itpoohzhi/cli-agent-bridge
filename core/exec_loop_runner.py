"""Универсальный цикл исполнения и ограниченный коллектор ответа транспорта."""
from __future__ import annotations

# pyright: strict

from collections.abc import Callable, Mapping
import json
import threading
import time
from typing import TypeVar, cast, final

from core.exec_loop_policy import check_wire_budget, merge_usage
from core.exec_loop_tools_schema import (
    build_sanitized_upstream_headers, build_sanitized_upstream_request,
    build_tool_schemas_for_profile, sanitize_message,
)
from core.exec_loop_types import (
    ERR_EXEC_LOOP_CANCELLED, ERR_EXEC_LOOP_CONTEXT_BUDGET, ERR_EXEC_LOOP_MAX_TURNS,
    ERR_EXEC_LOOP_UPSTREAM, AdapterInvokeFn, CancelCheckFn, ExecLoopContext,
    InnerTurnResult, LoopOutcome, LoopSinkProtocol, ToolCallRequest,
    ToolExecutionResult, ToolExecutorProtocol,
)


T = TypeVar("T")


def _mapping(value: object) -> Mapping[str, object]:
    """Сузить произвольное значение JSON до объекта."""
    return cast(Mapping[str, object], value) if isinstance(value, dict) else {}


def _items(value: object) -> list[object]:
    """Сузить массив JSON без утечки динамических типов."""
    return cast(list[object], value) if isinstance(value, list) else []


@final
class _CollectorSink:
    """Собирает один внутренний ход, не пересылая промежуточный текст клиенту."""
    accepts_presend_errors: bool = False

    def __init__(self, cancel_check: CancelCheckFn | None = None) -> None:
        self._status = 200
        self._headers: list[tuple[str, str]] = []
        self._raw_chunks: list[bytes] = []
        self._sse_buf = b""
        self._content_parts: list[str] = []
        self._reasoning_parts: list[str] = []
        self._tool_calls_by_idx: dict[int, dict[str, str]] = {}
        self._finish_reason: str | None = None
        self._usage: dict[str, int] = {}
        self._error_code: str | None = None
        self._error_message: str | None = None
        self._bytes_seen = 0
        self._cancel_check = cancel_check
        self._is_sse = False

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        """Запомнить статус и формат ответа."""
        self._status, self._headers = status, list(headers)
        self._is_sse = any(k.lower() == "content-type" and
                           "text/event-stream" in v.lower() for k, v in headers)

    def write(self, data: bytes) -> None:
        """Ограничить память и разобрать завершённые строки SSE."""
        self._bytes_seen += len(data)
        if self._bytes_seen > 4 * 1024 * 1024:
            self._error_code, self._error_message = ERR_EXEC_LOOP_UPSTREAM, "response too large"
            return
        if not self._is_sse:
            self._raw_chunks.append(data)
            return
        self._sse_buf += data
        while b"\n" in self._sse_buf:
            line, self._sse_buf = self._sse_buf.split(b"\n", 1)
            self._line(line)

    def _line(self, line: bytes) -> None:
        """Обработать строку данных, игнорируя служебные поля SSE."""
        if line.startswith(b"data:") and line[5:].strip() != b"[DONE]":
            self._parse(line[5:].strip())

    def _parse(self, raw: bytes) -> None:
        """Разобрать JSON и явно отметить повреждённый ответ."""
        try:
            self._chunk(_mapping(cast(object, json.loads(raw))))
        except (ValueError, UnicodeError, RecursionError):
            self._error_code, self._error_message = ERR_EXEC_LOOP_UPSTREAM, "invalid upstream JSON"

    def _chunk(self, chunk: Mapping[str, object]) -> None:
        """Сохранить последнюю статистику и данные первого completion."""
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            self._usage = {k: v for k, v in _mapping(cast(object, usage)).items() if type(v) is int and v >= 0}
        error = _mapping(chunk.get("error"))
        if error:
            self._error_code = str(error.get("code") or error.get("type") or ERR_EXEC_LOOP_UPSTREAM)
            self._error_message = str(error.get("message") or "upstream error")
        choices = _items(chunk.get("choices"))
        if not choices:
            return
        choice = _mapping(choices[0])
        reason = choice.get("finish_reason")
        if isinstance(reason, str):
            self._finish_reason = reason
        delta = _mapping(choice.get("delta", choice.get("message")))
        for key, parts in (("content", self._content_parts), ("reasoning_content", self._reasoning_parts)):
            if isinstance(value := delta.get(key), str):
                parts.append(value)
        for index, value in enumerate(_items(delta.get("tool_calls"))):
            self._call(_mapping(value), index)

    def _call(self, call: Mapping[str, object], fallback: int) -> None:
        """Склеить аргументы по индексу, сохраняя первые id и имя."""
        index = call.get("index", fallback)
        if type(index) is not int or index < 0:
            self._error_code = ERR_EXEC_LOOP_UPSTREAM
            return
        target = self._tool_calls_by_idx.setdefault(index, {"id": "", "name": "", "arguments": ""})
        function = _mapping(call.get("function"))
        for key, value in (("id", call.get("id")), ("name", function.get("name")),
                           ("arguments", function.get("arguments"))):
            if isinstance(value, str):
                if key == "arguments":
                    target[key] += value
                elif not target[key]:
                    target[key] = value

    def finalize(self) -> InnerTurnResult:
        """Вернуть независимый результат SSE либо обычного JSON."""
        if self._is_sse:
            if self._sse_buf:
                self._line(self._sse_buf)
                self._sse_buf = b""
        elif self._raw_chunks:
            self._parse(b"".join(self._raw_chunks))
            self._raw_chunks.clear()
        calls = tuple(ToolCallRequest(v["id"], v["name"], v["arguments"])
                      for idx in sorted(self._tool_calls_by_idx)
                      for v in (self._tool_calls_by_idx[idx],))
        return InnerTurnResult(self._status, "".join(self._content_parts),
                               "".join(self._reasoning_parts), calls, self._finish_reason,
                               self._usage, self._error_code, self._error_message)

    def client_gone(self) -> bool:
        """Передать проверку отмены владельцу запроса."""
        return self._cancel_check is not None and self._cancel_check()


@final
class ExecLoopRunner:
    """Владеет последовательностью ходов и единственным потоком записи клиенту."""

    def __init__(self, adapter_invoke: AdapterInvokeFn, tool_executor: ToolExecutorProtocol,
                 *, cancel_check: CancelCheckFn | None = None,
                 kill_switch_check: CancelCheckFn | None = None) -> None:
        self._adapter_invoke, self._tool_executor = adapter_invoke, tool_executor
        self._cancel_check, self._kill_switch_check = cancel_check, kill_switch_check
        self._write_lock = threading.Lock()
        self._sse_started = False
        self._model_id = self._request_id = ""
        self._created = 0
        self._executed_call_ids: set[str] = set()
        self._usage: dict[str, int] = {}
        self._turns_executed = self._tool_calls_executed = 0

    def _should_stop(self, sink: LoopSinkProtocol) -> bool:
        """Проверить отключение клиента, отмену и отзыв разрешения."""
        return sink.client_gone() or any(check is not None and check()
                                        for check in (self._cancel_check, self._kill_switch_check))

    def _send(self, sink: LoopSinkProtocol, payload: Mapping[str, object], done: bool = False) -> None:
        """Атомарно записать кадр вместе с необязательным терминатором."""
        if "choices" in payload:
            payload = {"id": self._request_id, "created": self._created, "model": self._model_id,
                       "object": "chat.completion.chunk", **payload}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with self._write_lock:
            sink.write(b"data: " + raw + b"\n\n" + (b"data: [DONE]\n\n" if done else b""))

    def _progress(self, sink: LoopSinkProtocol, text: str) -> None:
        """Отправить служебный текст исключительно в reasoning."""
        self._send(sink, {"choices": [{"index": 0, "delta": {"reasoning_content": text}}]})

    def _during(self, action: Callable[[], T], ctx: ExecLoopContext, sink: LoopSinkProtocol) -> T:
        """Поддерживать соединение и гарантированно присоединить поток таймера."""
        stopped = threading.Event()
        def tick() -> None:
            """Ожидать отменяемый интервал между служебными кадрами."""
            while not stopped.wait(ctx.limits.keepalive_interval_s):
                if self._should_stop(sink):
                    return
                try:
                    self._progress(sink, "[server-loop: keepalive]\n")
                except Exception:
                    return
        ticker = threading.Thread(target=tick, daemon=True)
        if ctx.stream:
            ticker.start()
        try:
            return action()
        finally:
            stopped.set()
            if ctx.stream:
                ticker.join()

    def _finish(self, sink: LoopSinkProtocol, turn: InnerTurnResult, code: str | None = None) -> LoopOutcome:
        """Закрыть wire настоящим результатом либо терминальной ошибкой."""
        message = turn.error_message or code or "upstream error"
        payload: dict[str, object] = {"error": {"message": message, "type": code, "code": code,
                                               "turns_executed": self._turns_executed,
                                               "tool_calls_executed": self._tool_calls_executed}}
        if code is None:
            field = "delta" if self._sse_started else "message"
            payload = {"object": "chat.completion.chunk" if self._sse_started else "chat.completion",
                       "choices": [{"index": 0, field: {"role": "assistant", "content": turn.content},
                                    "finish_reason": turn.finish_reason or "stop"}], "usage": self._usage}
        if code is None:
            payload.update(id=self._request_id, created=self._created, model=self._model_id)
        if self._sse_started:
            self._send(sink, payload, True)
        else:
            sink.start((turn.status_code if turn.status_code >= 400 else 502) if code else 200,
                       [("Content-Type", "application/json")])
            sink.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        return LoopOutcome(code is None, turn.content, None if code else turn.finish_reason or "stop",
                           self._usage, self._turns_executed, self._tool_calls_executed,
                           code, message if code else None)

    def _error(self, sink: LoopSinkProtocol, code: str) -> LoopOutcome:
        """Сформировать ошибку цикла без фиктивного успешного завершения."""
        return self._finish(sink, InnerTurnResult(400, "", "", (), None, {}), code)

    def _execute(self, call: ToolCallRequest, ctx: ExecLoopContext,
                 sink: LoopSinkProtocol) -> ToolExecutionResult:
        """Исключить повторное исполнение и проверить отмену перед эффектом."""
        if call.call_id in self._executed_call_ids:
            return ToolExecutionResult(call.call_id, call.name, False, "duplicate call id",
                                       error_code="exec_loop_duplicate_call")
        if self._should_stop(sink):
            return ToolExecutionResult(call.call_id, call.name, False, "cancelled",
                                       error_code=ERR_EXEC_LOOP_CANCELLED)
        self._executed_call_ids.add(call.call_id)
        if ctx.stream:
            self._progress(sink, f"[server-tool: {call.name}]\n")
        result = self._during(lambda: self._tool_executor.execute(call, ctx), ctx, sink)
        self._tool_calls_executed += 1
        return result

    def _append_tools(self, messages: list[dict[str, object]], turn: InnerTurnResult,
                      ctx: ExecLoopContext, sink: LoopSinkProtocol) -> None:
        """Добавить assistant и ровно один результат для каждого вызова."""
        messages.append({"role": "assistant", "content": turn.content or None, "tool_calls": [
            {"id": call.call_id, "type": "function", "function": {
                "name": call.name, "arguments": call.arguments_json}} for call in turn.tool_calls]})
        for call in turn.tool_calls:
            res = self._execute(call, ctx, sink)
            messages.append({"role": "tool", "tool_call_id": call.call_id, "content": json.dumps({
                "ok": res.ok, "output": res.output, "truncated": res.truncated,
                "exit_code": res.exit_code, "error_code": res.error_code}, ensure_ascii=False)})

    def run(self, ctx: ExecLoopContext, initial_request: Mapping[str, object],
            headers: Mapping[str, str], client_sink: LoopSinkProtocol) -> LoopOutcome:
        """Выполнить ограниченную последовательность ходов и освободить runtime."""
        try:
            self._model_id, self._created = ctx.model_id, int(time.time())
            self._request_id = ctx.request_id or f"chatcmpl-{time.time_ns()}"
            messages = [clean for item in _items(initial_request.get("messages"))
                        if (clean := sanitize_message(_mapping(item))) is not None]
            tools = build_tool_schemas_for_profile(ctx.profile, unrestricted_coder=ctx.unrestricted_coder)
            sanitized_headers = build_sanitized_upstream_headers(headers)
            if ctx.stream:
                client_sink.start(200, [("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache")])
                self._sse_started = True
                self._progress(client_sink, f"[server-loop: start profile={ctx.profile}]\n")
            for _ in range(ctx.limits.max_turns):
                if self._should_stop(client_sink):
                    return self._error(client_sink, ERR_EXEC_LOOP_CANCELLED)
                req = build_sanitized_upstream_request(initial_request, messages, tools, model_id=ctx.model_id)
                ok_budget, _est, _ceil = check_wire_budget(req, ctx.limits)
                if not ok_budget:
                    return self._error(client_sink, ERR_EXEC_LOOP_CONTEXT_BUDGET)
                collector = _CollectorSink(lambda: self._should_stop(client_sink))
                raw_body = json.dumps(req, ensure_ascii=False).encode("utf-8")
                self._during(lambda: self._adapter_invoke(req, raw_body, sanitized_headers, collector), ctx, client_sink)
                turn = collector.finalize()
                self._turns_executed += 1
                self._usage = merge_usage(self._usage, turn.usage)
                if self._should_stop(client_sink):
                    return self._error(client_sink, ERR_EXEC_LOOP_CANCELLED)
                if turn.status_code >= 400 or turn.error_code:
                    return self._finish(client_sink, turn, turn.error_code or ERR_EXEC_LOOP_UPSTREAM)
                if not turn.tool_calls:
                    return self._finish(client_sink, turn)
                self._append_tools(messages, turn, ctx, client_sink)
            return self._error(client_sink, ERR_EXEC_LOOP_CANCELLED if self._should_stop(client_sink)
                               else ERR_EXEC_LOOP_MAX_TURNS)
        finally:
            self._tool_executor.close()
