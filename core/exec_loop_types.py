"""Неизменяемые контракты универсального цикла исполнения инструментов."""

# pyright: strict

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Protocol

ERR_EXEC_LOOP_MAX_TURNS: Final[str] = "exec_loop_max_turns_exceeded"
ERR_EXEC_LOOP_CONTEXT_BUDGET: Final[str] = "exec_loop_context_budget_exceeded"
ERR_EXEC_LOOP_CANCELLED: Final[str] = "exec_loop_cancelled"
ERR_EXEC_LOOP_UPSTREAM: Final[str] = "exec_loop_upstream_error"
ERR_EXEC_LOOP_MALFORMED_TOOL: Final[str] = "exec_loop_malformed_tool_call"
ERR_EXEC_LOOP_TOOL_FORBIDDEN: Final[str] = "exec_loop_tool_forbidden"


@dataclass(frozen=True, slots=True)
class ExecLoopLimits:
    """Настраиваемые ограничения с безопасными значениями по умолчанию."""

    max_turns: int = 24
    tool_timeout_s: float = 3600.0
    tool_output_max_bytes: int = 16384
    keepalive_interval_s: float = 15.0
    model_context_tokens: int = 340000
    reserved_output_tokens: int = 64000
    safety_margin_ratio: float = 0.15


@dataclass(frozen=True, slots=True)
class ExecLoopContext:
    """Политика и идентификаторы одного запроса."""

    profile: str
    canonical_cwd: str
    sensitive_roots: tuple[str, ...]
    unrestricted_coder: bool
    limits: ExecLoopLimits
    model_id: str
    stream: bool
    request_id: str


@dataclass(frozen=True, slots=True)
class ToolCallRequest:
    """Вызов инструмента до разбора аргументов."""

    call_id: str
    name: str
    arguments_json: str


@dataclass(frozen=True, slots=True)
class ToolExecutionResult:
    """Результат исполнения с явным признаком усечения."""

    call_id: str
    name: str
    ok: bool
    output: str
    truncated: bool = False
    exit_code: int | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class InnerTurnResult:
    """Нормализованный результат одного обращения к модели."""

    status_code: int
    content: str
    reasoning_content: str
    tool_calls: tuple[ToolCallRequest, ...]
    finish_reason: str | None
    usage: Mapping[str, int]
    error_code: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        """Изолировать статистику от последующих изменений исходного словаря."""
        object.__setattr__(self, "usage", MappingProxyType(dict(self.usage)))


@dataclass(frozen=True, slots=True)
class LoopOutcome:
    """Итог цикла с накопленной статистикой."""

    ok: bool
    content: str
    finish_reason: str | None
    usage: Mapping[str, int]
    turns_executed: int
    tool_calls_executed: int
    error_code: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        """Зафиксировать независимый неизменяемый снимок статистики."""
        object.__setattr__(self, "usage", MappingProxyType(dict(self.usage)))


class LoopSinkProtocol(Protocol):
    """Приёмник ответа и признак отключения клиента."""

    def start(self, status: int, headers: list[tuple[str, str]]) -> None: ...
    def write(self, data: bytes) -> None: ...
    def client_gone(self) -> bool: ...


class AdapterInvokeFn(Protocol):
    """Вызов транспорта через универсальный контракт."""

    def __call__(
        self, request: Mapping[str, object], raw_body: bytes,
        headers: Mapping[str, str], sink: LoopSinkProtocol,
    ) -> None: ...


class ToolExecutorProtocol(Protocol):
    """Исполнитель с явным освобождением ресурсов."""

    def execute(self, call: ToolCallRequest, ctx: ExecLoopContext) -> ToolExecutionResult: ...
    def close(self) -> None: ...


class CancelCheckFn(Protocol):
    """Проверка отмены без зависимости от механизма синхронизации."""

    def __call__(self) -> bool: ...
