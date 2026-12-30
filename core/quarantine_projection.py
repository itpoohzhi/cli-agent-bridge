"""Проекции состояния карантина для административных представлений."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from core.runtime_env import bounded_int

PROBE_STALL_THRESHOLD_ENV = "BRIDGE_QUARANTINE_PROBE_STALL_THRESHOLD_S"


def read_probe_stall_threshold_s(env: Mapping[str, str]) -> int:
    """Читает допустимый порог задержки восстановления в секундах."""
    return bounded_int(env, PROBE_STALL_THRESHOLD_ENV, 300, 30, 86400)


def classify_recovery_phase(
    *, is_penalized: bool, remaining_cooldown: float, state: str, last_detail: str = "",
) -> str:
    """Определяет фазу; активное удержание важнее запущенной пробы."""
    if not is_penalized:
        return "live"
    if last_detail == "capacity_exhausted":
        return "capacity_exhausted"
    if state in ("HARD_EXCLUDE_UNVERIFIED", "INVALID_KEY"):
        return "hard_excluded"
    if remaining_cooldown > 0.0:
        return "timed_hold"
    if state in ("PROBING", "PROBE", "PROBE_RESERVED"):
        return "probe_in_flight"
    return "awaiting_recovery"


def _seconds(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def project_sq_admin_entry(
    entry: Mapping[str, Any], *, now_s: float, state: str = "", last_detail: str = "",
    transport: str = "", key: str = "", probe_ready: bool | None = None,
    stall_threshold_s: int | None = None, engine: str = "sq",
) -> dict[str, Any]:
    """Дополняет снимок SQ, не меняя признак карантина или исходную запись."""
    is_penalized = bool(entry.get("is_penalized", False))
    remaining_cooldown = _seconds(entry.get("remaining_cooldown"))
    penalized_until = _seconds(entry.get("penalized_until"))
    route_key = key or str(entry.get("model", ""))
    phase = classify_recovery_phase(
        is_penalized=is_penalized, remaining_cooldown=remaining_cooldown,
        state=state, last_detail=last_detail,
    )
    cooldown_expired = bool(
        is_penalized and remaining_cooldown == 0.0 and 0.0 < penalized_until <= now_s
    )
    overdue_s = round(max(0.0, now_s - penalized_until), 3) if cooldown_expired else 0.0
    threshold = (
        read_probe_stall_threshold_s(os.environ) if stall_threshold_s is None else stall_threshold_s
    )
    return {
        **entry,
        "engine": engine,
        "key": route_key,
        "route_key": route_key,
        "transport": transport,
        "sq_state": state,
        "last_detail": last_detail,
        "recovery_phase": phase,
        "cooldown_expired": cooldown_expired,
        "recovery_overdue_s": overdue_s,
        "probe_ready": probe_ready,
        "probe_stalled": bool(
            (phase == "awaiting_recovery" and overdue_s >= threshold)
            or (cooldown_expired and probe_ready is False)
        ),
    }


def build_sq_capacity_summary(
    *, tracked_pairs: int, max_pairs: int, non_live_pairs: int,
) -> dict[str, Any]:
    """Показывает исчерпание ёмкости без создания записей об отказах в допуске."""
    return {
        "tracked_pairs": tracked_pairs,
        "max_pairs": max_pairs,
        "non_live_pairs": non_live_pairs,
        "at_capacity": tracked_pairs >= max_pairs and non_live_pairs >= max_pairs,
    }


def _normalized_key(entry: Mapping[str, Any]) -> str:
    for name in ("key", "model"):
        value: object = entry.get(name)
        if isinstance(value, str) and (key := value.strip().casefold()):
            return key
    return ""


def merge_v2_and_sq_entries(
    v2_entries: list[dict[str, Any]], sq_entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Сохраняет все строки v2 и дополняет их отсутствующими строками SQ."""
    v2_keys = {key for entry in v2_entries if (key := _normalized_key(entry))}
    # Строки без ключа нельзя считать одним маршрутом.
    missing_sq = {
        key or index: entry
        for index, entry in enumerate(sq_entries)
        if (key := _normalized_key(entry)) not in v2_keys
    }
    return [*v2_entries, *missing_sq.values()]
