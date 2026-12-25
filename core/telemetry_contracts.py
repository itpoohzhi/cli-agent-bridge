"""Layer 0 контракты телеметрии: типы, неизменяемые DTO, протоколы и манифест схемы."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, final, runtime_checkable

__all__ = (
    "BRIDGE_REQUESTS_SCHEMA_MANIFEST",
    "EventIdentity",
    "EventRecordLike",
    "MetricsSnapshot",
    "QualityReport",
    "SegmentKey",
    "SessionIndexSummary",
    "SinkAckCursor",
    "SinkAdapterProtocol",
    "SinkName",
    "SinkOverflowGap",
    "SinkState",
    "SnapshotProvider",
    "TelemetryBackendKind",
)

type EventRecordLike = Mapping[str, object]


class TelemetryBackendKind(str, Enum):
    """Поддерживаемые движки хранения телеметрии."""

    AUTO = "auto"
    DUCKDB = "duckdb"
    SQLITE = "sqlite"


class SinkName(str, Enum):
    """Имена приёмников событий телеметрии."""

    USAGE_JSONL = "usage_jsonl"
    DB = "db"
    CLI_USAGE_JSONL = "cli_usage_jsonl"


class SinkState(str, Enum):
    """Жизненный цикл приёмника телеметрии."""

    DISABLED = "disabled"
    ACTIVE = "active"
    RETRY_BACKOFF = "retry_backoff"
    DEGRADED_OVERFLOW = "degraded_overflow"
    QUIESCING = "quiescing"
    QUIESCED = "quiesced"


@final
@dataclass(frozen=True, slots=True)
class EventIdentity:
    """Детерминированный идентификатор события телеметрии."""

    source_id: str
    event_id: str
    payload_hash: str


@final
@dataclass(frozen=True, slots=True)
class SegmentKey:
    """Унифицированный ключ сегмента спула (Consent Stage 2)."""

    segment_uid: str
    first_line_sha256: str
    created_ns: int
    inode: int
    rel_path: str = ""
    dev: int = 0


@final
@dataclass(frozen=True, slots=True)
class SinkAckCursor:
    """Позиция подтверждённой доставки сегмента для конкретного приёмника."""

    sink: SinkName
    segment_key: SegmentKey
    offset: int
    last_event_key: str
    state: SinkState
    error_count: int = 0
    next_retry_epoch: float = 0.0
    schema_version: int = 1


@final
@dataclass(frozen=True, slots=True)
class SinkOverflowGap:
    """Зафиксированный разрыв доставки при переполнении приёмника."""

    sink: SinkName
    segment_key: SegmentKey
    dropped_events: int
    detected_ts_epoch: float
    reason: str


@final
@dataclass(frozen=True, slots=True)
class QualityReport:
    """Счётчики качества нормализации и санитизации событий телеметрии."""

    coerced_ts_count: int = 0
    redacted_error_count: int = 0
    rate_limited_502_count: int = 0
    digest_present_count: int = 0
    digest_total_count: int = 0


@final
@dataclass(frozen=True, slots=True)
class SessionIndexSummary:
    """Сводка состояния индексатора локальных сессий."""

    enabled: bool = False
    scanned_files: int = 0
    indexed_sessions: int = 0
    skipped_unchanged: int = 0
    symlink_rejected: int = 0
    error_count: int = 0
    db_bytes: int = 0
    last_scan_ts: float = 0.0


@final
@dataclass(frozen=True, slots=True)
class MetricsSnapshot:
    """Неизменяемый снимок наблюдаемости конвейера телеметрии."""

    schema_version: str = "1.0"
    spool_lag_bytes: int = 0
    rows_per_flush: float = 0.0
    db_backend_configured: str = "auto"
    db_backend_effective: str = "sqlite"
    db_fallback_used: bool = False
    db_fallback_reason: str = ""
    sink_states: tuple[tuple[str, str], ...] = ()
    sink_overflow_counts: tuple[tuple[str, int], ...] = ()
    quality: QualityReport = QualityReport()
    session_index: SessionIndexSummary = SessionIndexSummary()
    updated_epoch: float = 0.0


@runtime_checkable
class SinkAdapterProtocol(Protocol):
    """Контракт адаптера приёмника батчей телеметрии."""

    @property
    def sink_name(self) -> SinkName: ...

    def write_batch(self, events: Sequence[EventRecordLike]) -> int: ...

    def recover_tail_keys(self, limit: int) -> frozenset[str]: ...


@runtime_checkable
class SnapshotProvider(Protocol):
    """Контракт поставщика снимка метрик телеметрии."""

    def get_snapshot(self) -> MetricsSnapshot: ...


BRIDGE_REQUESTS_SCHEMA_MANIFEST: tuple[str, ...] = (
    "request_id",
    "ts_epoch",
    "ts_iso",
    "client_ip",
    "client_port",
    "user_agent",
    "subagent_id",
    "subagent_role",
    "client_kind",
    "auth_mode",
    "http_method",
    "endpoint",
    "model",
    "backend_id",
    "route_mode",
    "outbound_target",
    "egress_proxy",
    "stream",
    "status_code",
    "error_type",
    "queue_ms",
    "ttfb_ms",
    "total_ms",
    "stream_chunks",
    "prompt_tokens",
    "completion_tokens",
    "cached_tokens",
    "total_tokens",
    "response_bytes",
    "reasoning_tokens",
    "usage_present",
    "usage_source",
    "usage_missing_reason",
    "cache_creation_tokens",
    "turn_id",
    "canon_version",
    "history_digest_prefix",
    "fallback_count",
    "retry_count",
    "hash_mismatch_count",
    "bridge_source",
    "effort",
    "account_id",
    "plan",
    "total_credits",
    "finish_reason",
)
