"""Классификация входящих событий карантинной машины (AD-004)."""

from __future__ import annotations

# AD-005: TRANSPORT (502/504/connection) — инфраструктурный сбой, паритет v1
# _is_infrastructure_network_error; не считается в страйки, журналируется как ignored.
COUNTING_FAILURE_CLASSES: frozenset[str] = frozenset({"ROUTE", "QUOTA"})
IGNORED_CLASSES: frozenset[str] = frozenset(
    {
        "TRANSPORT", "MANUAL_SWITCH", "CLIENT_CANCEL", "LATENCY_ONLY", "UNKNOWN",
        "READ_ERROR", "LOCAL_BACKPRESSURE",
    }
)
KNOWN_CLASSES: frozenset[str] = COUNTING_FAILURE_CLASSES | IGNORED_CLASSES | frozenset({"OK_200"})


def normalize_class(klass: str | None) -> str:
    """Нормализует неизвестный или пустой класс к UNKNOWN (не карантинит)."""
    if not isinstance(klass, str):
        return "UNKNOWN"
    cleaned = klass.strip().upper()
    if cleaned in KNOWN_CLASSES:
        return cleaned
    return "UNKNOWN"


def is_counting_failure(klass: str) -> bool:
    """Возвращает True для отказов, влияющих на окна GRACE и карантин."""
    return klass in COUNTING_FAILURE_CLASSES


def is_ignored_class(klass: str) -> bool:
    """Возвращает True для классов, не создающих карантин и не меняющих окна."""
    return klass in IGNORED_CLASSES
