"""Неизменяемые типы универсального скользящего карантина без ввода-вывода."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

@dataclass(frozen=True, slots=True)
class PairKey:
    """Ключ модели и стабильного настроенного маршрута, а не вида бэкенда."""

    model_id: str
    transport_id: str

    def __post_init__(self) -> None:
        """Проверяет непустые строковые идентификаторы без их преобразования."""
        for name in ("model_id", "transport_id"):
            value: object = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name}: требуется непустая строка")

class HealthState(str, Enum):
    """Состояния доступности пары."""

    LIVE = "LIVE"
    QUARANTINED = "QUARANTINED"
    PROBING = "PROBING"

class Outcome(str, Enum):
    """Классификация исхода запроса или пробы."""

    SUCCESS = "SUCCESS"
    FAIL_429 = "FAIL_429"
    FAIL_503 = "FAIL_503"
    FAIL_TIMEOUT = "FAIL_TIMEOUT"
    FAIL_TRANSPORT = "FAIL_TRANSPORT"
    FAIL_OTHER = "FAIL_OTHER"
    FAIL_TERMINAL = "FAIL_TERMINAL"

@dataclass(frozen=True, slots=True)
class OutcomeSample:
    """Наблюдение принятого исхода трафика с переданным временем."""

    at_s: float
    outcome: Outcome

@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Результат пробы с эпохой для отбрасывания устаревших событий."""

    pair: PairKey
    epoch: int
    outcome: Outcome
    at_s: float
    status_code: int | None = None
    retry_after_s: float | None = None
    detail: str = ""

@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    """Снимок настроек политики, планировщика и владельца состояния."""

    enabled: bool = False
    failure_threshold: int = 5
    quarantine_ttl_s: float = 300.0
    probe_interval_s: float = 300.0
    probe_deadline_s: float = 5.0
    probe_cleanup_s: float = 1.0
    max_concurrent_probes: int = 8
    max_probe_intents: int = 128
    queue_timeout_s: float = 96.0
    max_pairs: int = 128
    window_s: float = 300.0
    error_rate_threshold: float = 0.25
    min_samples: int = 4
    max_window_samples: int = 512
    tick_interval_s: float = 1.0
    checkpoint_flush_interval_s: float = 1.0
    probe_max_tokens: int = 1
    probe_response_max_bytes: int = 65536
    checkpoint_max_bytes: int = 8388608
    file_lock_timeout_s: float = 0.5
    file_lock_poll_s: float = 0.02
    ticker_join_timeout_s: float = 7.0
    single_route_protection_enabled: bool = False
    respect_quota_signal: bool = True
    quota_ceiling_max_s: float = 604800.0

    @property
    def quarantine_ceiling_s(self) -> float:
        """Потолок суммарного срока карантина из SSOT-настроек."""
        return self.quarantine_ttl_s * self.failure_threshold

@dataclass(frozen=True, slots=True)
class Decision:
    """Решение о допуске запроса в конкретной эпохе пары."""

    allow: bool
    reason: str
    epoch: int
    pair: PairKey
    state: HealthState
    is_probe: bool = False

class EffectKind(str, Enum):
    """Виды намерений, исполняемых внешним владельцем эффектов."""

    SCHEDULE_PROBE = "SCHEDULE_PROBE"
    MIRROR_CACHE_SET = "MIRROR_CACHE_SET"
    MIRROR_CACHE_CLEAR = "MIRROR_CACHE_CLEAR"
    PERSIST_CHECKPOINT = "PERSIST_CHECKPOINT"
    EMIT_METRIC = "EMIT_METRIC"

@dataclass(frozen=True, slots=True)
class Effect:
    """Описание эффекта без его исполнения."""

    kind: EffectKind
    pair: PairKey | None = None
    at_s: float = 0.0
    detail: str = ""
    ttl_s: float = 0.0
