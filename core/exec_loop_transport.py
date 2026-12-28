"""Агент-агностическая обёртка CLI server-loop с подавлением встроенных инструментов."""

# pyright: strict

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import json
import threading
from typing import Any, Final, cast

from core.backend_adapter import TurnContext
from core.exec_loop_types import LoopSinkProtocol
from core.exec_profile_telemetry import get_exec_telemetry
from core.tool_emulation import ToolCallParser, _messages_to_prompt  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]

DEFAULT_CLI_CODER_MAX_SLOTS: Final[int] = 20
DEFAULT_CLI_RSS_WATERMARK_BYTES: Final[int] = 512 * 1024 * 1024
SUPPRESSED_SLOT_PROFILE: Final[str] = "tools-suppressed"


class CliTransportBusyError(RuntimeError):
    """Свободных CLI-слотов нет или превышен порог RSS (503 busy)."""


@dataclass(frozen=True, slots=True)
class CliTransportPolicy:
    """Лимиты ёмкости и принудительного подавления встроенных CLI-инструментов."""

    max_slots: int = DEFAULT_CLI_CODER_MAX_SLOTS
    rss_watermark_bytes: int = DEFAULT_CLI_RSS_WATERMARK_BYTES
    slot_profile: str = SUPPRESSED_SLOT_PROFILE
    suppress_builtin_tools: bool = True


def enforce_suppressed_cli_request(
    request: Mapping[str, object],
    policy: CliTransportPolicy | None = None,
) -> dict[str, object]:
    """Принудительно отключает встроенные инструменты и нативный режим CLI-адаптера."""
    active = policy or CliTransportPolicy()
    sanitized = dict(request)
    sanitized["slot_profile"] = active.slot_profile
    sanitized["suppress_builtin_tools"] = True
    sanitized["agent_tools"] = False
    sanitized["emulate_tools"] = True
    return sanitized


def enforce_suppressed_cli_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Проставляет заголовок подавления встроенных инструментов без передачи секретов."""
    result = dict(headers)
    result["X-Slot-Profile"] = SUPPRESSED_SLOT_PROFILE
    result["X-Suppress-Builtin-Tools"] = "1"
    return result


class CliSlotGate:
    """Ограничивает одновременные CLI server-loop ходы и проверяет порог RSS."""

    def __init__(
        self,
        *,
        rss_reader: Callable[[], int] | None = None,
        on_busy: Callable[[], None] | None = None,
    ) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._active: dict[str, int] = {}
        self._rss_reader: Callable[[], int] | None = rss_reader
        self._on_busy: Callable[[], None] | None = on_busy

    def active_count(self, protocol: str) -> int:
        with self._lock:
            return self._active.get(protocol, 0)

    def reset(self) -> None:
        with self._lock:
            self._active.clear()

    @contextmanager
    def acquire(self, protocol: str, policy: CliTransportPolicy) -> Generator[None]:
        """Атомарно резервирует слот протокола; при нехватке/RSS немедленно отказывает."""
        if self._rss_reader is not None and self._rss_reader() > policy.rss_watermark_bytes:
            if self._on_busy is not None:
                self._on_busy()
            raise CliTransportBusyError("cli_rss_watermark_exceeded")
        with self._lock:
            used = self._active.get(protocol, 0)
            if used >= policy.max_slots:
                if self._on_busy is not None:
                    self._on_busy()
                raise CliTransportBusyError("cli_coder_slots_busy")
            self._active[protocol] = used + 1
        try:
            yield
        finally:
            with self._lock:
                remaining = self._active.get(protocol, 1) - 1
                if remaining <= 0:
                    self._active.pop(protocol, None)
                else:
                    self._active[protocol] = remaining


class CliServerLoopTransport:
    """Однократная обёртка CLI-адаптера для ExecLoopRunner (0 retry/failover)."""

    def __init__(
        self,
        protocol: str,
        adapter_call: Callable[[Mapping[str, object], bytes, Mapping[str, str], LoopSinkProtocol], None],
        *,
        policy: CliTransportPolicy | None = None,
        gate: CliSlotGate | None = None,
    ) -> None:
        if not protocol:
            raise ValueError("protocol_required")
        self._protocol: str = protocol
        self._adapter_call = adapter_call
        self._policy: CliTransportPolicy = policy or CliTransportPolicy()
        self._gate: CliSlotGate = gate or CliSlotGate()

    @property
    def protocol(self) -> str:
        return self._protocol

    @property
    def policy(self) -> CliTransportPolicy:
        return self._policy

    def invoke(
        self,
        request: Mapping[str, object],
        raw_body: bytes,
        headers: Mapping[str, str],
        sink: LoopSinkProtocol,
    ) -> None:
        """Выполняет ровно один подавленный ход под защитой слота и порога RSS."""
        safe_request = enforce_suppressed_cli_request(request, self._policy)
        safe_headers = enforce_suppressed_cli_headers(headers)
        with self._gate.acquire(self._protocol, self._policy):
            self._adapter_call(safe_request, raw_body, safe_headers, sink)


def _format_openai_tool_calls(raw_calls: list[object]) -> list[dict[str, object]]:
    """Преобразует ToolCall или dict-вызовы адаптера в OpenAI wire-формат."""
    formatted: list[dict[str, object]] = []
    for idx, call in enumerate(raw_calls):
        if isinstance(call, Mapping):
            item = cast(Mapping[str, object], call)
            fn = item.get("function")
            fn_map: Mapping[str, object] = cast(Mapping[str, object], fn) if isinstance(fn, Mapping) else cast(Mapping[str, object], {})
            name = str(fn_map.get("name") or item.get("name") or "")
            args = fn_map.get("arguments", item.get("arguments", "{}"))
            args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            cid = str(item.get("id") or f"call_{idx + 1}")
        else:
            fn_obj: object = getattr(call, "function", None)
            name = str(getattr(fn_obj, "name", "") or "")
            args_raw: object = getattr(fn_obj, "arguments", "{}")
            args_str = args_raw if isinstance(args_raw, str) else json.dumps(args_raw, ensure_ascii=False)
            cid = str(getattr(call, "id", "") or f"call_{idx + 1}")
        if name:
            formatted.append({"id": cid, "type": "function", "function": {"name": name, "arguments": args_str}})
    return formatted


def _parse_emulated_turn(text: str, raw_calls: list[object]) -> tuple[str, list[dict[str, object]], bool]:
    """Разбирает tool_calls адаптера или эмулированные блоки <tool_call> в тексте."""
    calls = _format_openai_tool_calls(raw_calls)
    if calls or "<tool_call>" not in text:
        return text, calls, False
    content_parts: list[str] = []
    parsed: list[dict[str, object]] = []

    def _on_content(delta: str) -> None:
        content_parts.append(delta)

    def _on_tool(call: dict[str, Any]) -> None:  # pyright: ignore[reportExplicitAny]
        parsed.append(cast(dict[str, object], call))

    parser = ToolCallParser(_on_content, _on_tool)
    parser.feed(text)
    unclosed = parser.has_open_tool_call()
    if unclosed:
        _ = get_exec_telemetry().inc("unclosed_tool_call")
        return "", [], True
    parser.finish()
    return "".join(content_parts), _format_openai_tool_calls(cast(list[object], parsed)), False


@dataclass(frozen=True, slots=True)
class CliTurnMeta:
    """Метаданные одного CLI server-loop хода для адаптера SPI v2."""

    model_id: str
    target_model: str
    effort: str
    cwd: str
    backend_id: str
    request_id: str
    cancel_event: object = None


def _build_cli_turn_context(
    request: Mapping[str, object], meta: CliTurnMeta, sink: LoopSinkProtocol,
) -> TurnContext:
    raw_messages = request.get("messages")
    messages = list(cast(list[object], raw_messages)) if isinstance(raw_messages, list) else []
    raw_tools = request.get("tools")
    tools = list(cast(list[object], raw_tools)) if isinstance(raw_tools, list) else None
    tool_choice = request.get("tool_choice")
    prompt = _messages_to_prompt(messages, tools=tools, tool_choice=tool_choice)
    return TurnContext(
        model=meta.model_id, effort=meta.effort or "medium", prompt=prompt,
        backend=meta.backend_id, route="exec_server_loop", autonomy="off", cwd=meta.cwd,
        emulate_tools=bool(tools),
        tool_schemas={"tools": tools, "tool_choice": tool_choice} if tools else None,
        stream=False, client_gone=sink.client_gone, rid=meta.request_id,
        cancel_event=meta.cancel_event, target_model=meta.target_model or meta.model_id,
    )


def _emit_cli_turn_result(result: object, meta: CliTurnMeta, sink: LoopSinkProtocol) -> None:
    err = str(getattr(result, "err", "") or "")
    rc = int(getattr(result, "rc", 0) or 0)
    state = str(getattr(result, "state", "done") or "done")
    if state in ("error", "cancelled", "live_invalidated") or (err and rc != 0):
        code = 504 if "timeout" in err.lower() else 502
        body = json.dumps({"error": {"message": err or state, "type": state, "code": state}}).encode("utf-8")
        sink.start(code, [("Content-Type", "application/json")])
        sink.write(body)
        return
    raw_text = str(getattr(result, "text", "") or "")
    raw_calls_obj: object = getattr(result, "tool_calls", ())
    raw_calls = list(cast(list[object] | tuple[object, ...], raw_calls_obj)) if isinstance(raw_calls_obj, (list, tuple)) else []
    content, tool_calls, unclosed = _parse_emulated_turn(raw_text, raw_calls)
    if unclosed:
        body = json.dumps({"error": {"message": "unclosed tool_call block", "type": "unclosed_tool_call", "code": "unclosed_tool_call"}}).encode("utf-8")
        sink.start(502, [("Content-Type", "application/json")])
        sink.write(body)
        return
    usage_obj: object = getattr(result, "usage", None)
    usage = {
        "prompt_tokens": int(getattr(usage_obj, "input_tokens", 0) or 0),
        "completion_tokens": int(getattr(usage_obj, "output_tokens", 0) or 0),
        "total_tokens": int(getattr(usage_obj, "total_tokens", 0) or 0),
    } if usage_obj is not None else {}
    message: dict[str, object] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    payload = {
        "id": meta.request_id or "exec-loop", "object": "chat.completion", "model": meta.model_id,
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool_calls else "stop"}],
        "usage": usage,
    }
    sink.start(200, [("Content-Type", "application/json")])
    sink.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def invoke_cli_backend_adapter(
    adapter: object, request: Mapping[str, object], meta: CliTurnMeta, sink: LoopSinkProtocol,
) -> None:
    """Адаптирует SPI v2 BackendAdapter (execute_turn) к OpenAI JSON для ExecLoopRunner."""
    turn_ctx = _build_cli_turn_context(request, meta, sink)
    execute_turn = cast(Callable[[TurnContext, object], object], getattr(adapter, "execute_turn"))
    _emit_cli_turn_result(execute_turn(turn_ctx, None), meta, sink)
