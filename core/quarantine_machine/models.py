"""Модели данных, контракты API и валидация ключей/меток времени (AD-001, CD-001, CD-004)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict

VALID_STATES: frozenset[str] = frozenset({"LIVE", "GRACE", "QUARANTINE", "PROBE"})
VALID_SOURCES: frozenset[str] = frozenset({"traffic", "probe"})


class MetaDict(TypedDict):
    last_tick_at: float | None
    hard_exclude_digest: str | None
    hard_exclude_count: int


class RecordDict(TypedDict):
    key: str
    model: str
    transport: str
    state: str
    escalation_level: int
    quarantine_until: float | None
    amnesty_at: float | None
    probe_locked_until: float | None
    probe_attempted_at: float | None
    probe_count: int
    probe_extensions: int
    healthy_streak: int
    last_ok_at: float | None
    last_event_at: float | None
    grace_started_at: float | None
    landing_due_at: float | None
    fail_timestamps: list[float]
    sparse_fail_timestamps: list[float]
    legacy: bool
    legacy_fails: int | None
    # AD-003: additive, отсутствуют в старых ledger-v2.json (читать через .get)
    probe_request_id: NotRequired[str | None]
    probe_last_activity_at: NotRequired[float | None]


class LedgerDict(TypedDict):
    schema_version: int
    meta: MetaDict
    records: dict[str, RecordDict]


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    would_deny: bool = False


@dataclass(frozen=True)
class ProbeGrant:
    granted: bool
    reason: str
    probe_locked_until: float | None = None
    record: RecordDict | None = None


@dataclass(frozen=True)
class ClearResult:
    cleared: bool
    reason: str


@dataclass(frozen=True)
class Event:
    key: str
    klass: str
    source: str = "traffic"
    quota_reset_seconds: float | None = None


def is_valid_ts(value: Any) -> bool:
    """Валидная метка epoch seconds UTC: конечное число > 0 (не bool, не None)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def validate_now(now: Any) -> float:
    """Проверяет явный аргумент now (epoch seconds UTC)."""
    if not is_valid_ts(now):
        raise ValueError("now must be a positive finite epoch timestamp")
    return float(now)


def parse_pair_key(key: str) -> tuple[str, str]:
    """Проверяет ключ '<model>|<transport>': строго один '|', без '*' и крайних пробелов."""
    if not isinstance(key, str) or key.count("|") != 1 or "*" in key:
        raise ValueError(f"invalid pair key: {key!r}")
    model, transport = key.split("|")
    if not model or not transport or model != model.strip() or transport != transport.strip():
        raise ValueError(f"invalid pair key components: {key!r}")
    return model, transport


def make_default_record(
    key: str, *, legacy: bool = False, legacy_fails: int | None = None
) -> RecordDict:
    """Создаёт полную запись леджера v2 со всеми обязательными полями CD-001."""
    model, transport = parse_pair_key(key)
    return {
        "key": key,
        "model": model,
        "transport": transport,
        "state": "LIVE",
        "escalation_level": 0,
        "quarantine_until": None,
        "amnesty_at": None,
        "probe_locked_until": None,
        "probe_attempted_at": None,
        "probe_count": 0,
        "probe_extensions": 0,
        "healthy_streak": 0,
        "last_ok_at": None,
        "last_event_at": None,
        "grace_started_at": None,
        "landing_due_at": None,
        "fail_timestamps": [],
        "sparse_fail_timestamps": [],
        "legacy": legacy,
        "legacy_fails": legacy_fails,
        "probe_request_id": None,
        "probe_last_activity_at": None,
    }


def make_empty_ledger() -> LedgerDict:
    """Создаёт пустой валидный леджер v2."""
    return {
        "schema_version": 2,
        "meta": {
            "last_tick_at": None,
            "hard_exclude_digest": None,
            "hard_exclude_count": 0,
        },
        "records": {},
    }
