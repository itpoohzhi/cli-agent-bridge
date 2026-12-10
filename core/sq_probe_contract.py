"""Общий контракт однократной пробы доступности бэкенда."""

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from core.sq_types import PairKey, ProbeResult


class BackendKind(str, Enum):
    """Виды транспортов для маршрутизации проб."""

    PASSTHROUGH = "passthrough"
    GIGACHAT_GOPRO_OPENAI = "gigachat_gopro_openai"
    STDIO_RESIDENT = "stdio_resident"
    DROID = "droid"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class ProbeTarget:
    """Неизменяемая цель пробы с ограничениями времени и без повторов."""

    pair: PairKey
    backend_kind: str
    enabled: bool
    epoch: int
    deadline_s: float = 5.0
    cleanup_s: float = 1.0
    max_tokens: int = 1
    retries: int = 0

    def __post_init__(self) -> None:
        """Проверяет допустимые длительности, число токенов и запрет повторов."""
        if not 0 < self.deadline_s <= 5.0:
            raise ValueError("deadline_s: требуется 0 < значение <= 5.0")
        if not 0 < self.cleanup_s <= 1.0:
            raise ValueError("cleanup_s: требуется 0 < значение <= 1.0")
        if self.retries != 0:
            raise ValueError("retries: внутренние повторы пробы запрещены")
        if not self.max_tokens >= 1:
            raise ValueError("max_tokens: требуется значение >= 1")


class ProbeBackendAdapter(Protocol):
    """Контракт транспорта, исполняющего ровно одну попытку пробы."""

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Возвращает результат однократной пробы указанной цели."""
        ...


def is_probe_eligible(target: ProbeTarget) -> bool:
    """Разрешает пробы включённых целей, исключая транспорт Droid."""
    return target.enabled and target.backend_kind != BackendKind.DROID.value
