"""Независимые контракты жизненного цикла и диагностических хуков адаптера."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType

__all__ = (
    "LifecycleOwnership", "LifecyclePhase", "LifecycleDescriptor", "StartupResult",
    "DrainStatus", "HealthDetails", "ResponseHeaderEntry", "ResponseHeaderContext",
    "ResponseHeaders", "AdapterHooksMixin",
)

_EMPTY_MAPPING: Mapping[str, object] = MappingProxyType({})


class LifecycleOwnership(str, Enum):
    """Владелец операции жизненного цикла."""

    ENGINE = "ENGINE"
    ADAPTER = "ADAPTER"
    EXTERNAL = "EXTERNAL"


class LifecyclePhase(str, Enum):
    """Фаза выполнения операции жизненного цикла."""

    PRE_DRAIN = "pre_drain"
    DRAIN = "drain"
    SHUTDOWN = "shutdown"
    POST_SHUTDOWN = "post_shutdown"


@dataclass(frozen=True, slots=True)
class LifecycleDescriptor:
    """Описание операции, её владельца и зависимостей."""

    name: str
    ownership: LifecycleOwnership = LifecycleOwnership.ADAPTER
    phase: LifecyclePhase = LifecyclePhase.SHUTDOWN
    priority: int = 100
    depends_on: tuple[str, ...] = ()
    hook: Callable[[], object] | None = None


@dataclass(frozen=True, slots=True)
class StartupResult:
    """Результат подготовки адаптера к работе."""

    ok: bool = True
    reason: str = ""
    details: Mapping[str, object] = field(default_factory=lambda: _EMPTY_MAPPING)

    def __post_init__(self) -> None:
        object.__setattr__(self, "details", MappingProxyType(dict(self.details)))


@dataclass(frozen=True, slots=True)
class DrainStatus:
    """Состояние завершения активных ходов."""

    draining: bool = False
    active_count: int = 0
    reason: str = ""


@dataclass(frozen=True, slots=True)
class HealthDetails:
    """Готовность адаптера и дополнительные диагностические поля."""

    ready: bool = True
    active_count: int = 0
    fields: Mapping[str, object] = field(default_factory=lambda: _EMPTY_MAPPING)

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))


@dataclass(frozen=True, slots=True)
class ResponseHeaderEntry:
    """Одна запись заголовка ответа с сохранением повторяющихся имён."""

    name: str
    value: str


@dataclass(frozen=True, slots=True)
class ResponseHeaderContext:
    """Контекст формирования заголовков ответа."""

    path: str = ""
    status_code: int = 200
    draining: bool = False
    model: str = ""


@dataclass(frozen=True, slots=True)
class ResponseHeaders:
    """Упорядоченная неизменяемая последовательность заголовков ответа."""

    entries: tuple[ResponseHeaderEntry, ...] = ()

    def as_pairs(self) -> tuple[tuple[str, str], ...]:
        return tuple((entry.name, entry.value) for entry in self.entries)

    @classmethod
    def from_pairs(cls, pairs: Iterable[tuple[str, str]]) -> ResponseHeaders:
        return cls(entries=tuple(ResponseHeaderEntry(name, value) for name, value in pairs))


class AdapterHooksMixin:
    """Совместимые значения хуков по умолчанию без побочных эффектов."""

    def startup(self) -> StartupResult:
        return StartupResult(ok=True)

    def begin_drain(self) -> DrainStatus:
        return DrainStatus(draining=True, active_count=self.active_count())

    def active_count(self) -> int:
        return 0

    def health_details(self) -> HealthDetails:
        return HealthDetails(ready=True, active_count=self.active_count())

    def response_headers(self, ctx: ResponseHeaderContext | None = None) -> ResponseHeaders:
        return ResponseHeaders()

    def lifecycle_descriptors(self) -> tuple[LifecycleDescriptor, ...]:
        return ()
