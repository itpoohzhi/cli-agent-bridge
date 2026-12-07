"""Окна GRACE (W/T), назначение landing_due_at и гигиена полей (AD-001, AD-002)."""

from __future__ import annotations

from .config import QuarantineConfig
from .models import RecordDict


def prune_windows(record: RecordDict, now: float, cfg: QuarantineConfig) -> None:
    """Обрезает оба скользящих окна строго по порогам QuarantineConfig."""
    cutoff_w = now - float(cfg.STORM_WINDOW_SECONDS)
    cutoff_t = now - float(cfg.SPARSE_WINDOW_SECONDS)
    record["fail_timestamps"] = [ts for ts in record["fail_timestamps"] if ts > cutoff_w]
    record["sparse_fail_timestamps"] = [
        ts for ts in record["sparse_fail_timestamps"] if ts > cutoff_t
    ]


def evaluate_grace_trigger(record: RecordDict, now: float, cfg: QuarantineConfig) -> str | None:
    """Проверяет штормовой (приоритет) и разрежённый триггеры; фиксирует landing_due_at."""
    prune_windows(record, now, cfg)
    if record["landing_due_at"] is not None:
        return None
    win_w = record["fail_timestamps"]
    win_t = record["sparse_fail_timestamps"]
    if len(win_w) >= cfg.STORM_N:
        base = min(win_w)
        record["grace_started_at"] = base
        record["landing_due_at"] = base + float(cfg.LANDING_DELAY_SECONDS)
        return "STORM"
    if len(win_t) >= cfg.SPARSE_M:
        base = min(win_t)
        record["grace_started_at"] = base
        record["landing_due_at"] = base + float(cfg.LANDING_DELAY_SECONDS)
        return "SPARSE"
    return None


def can_close_grace(record: RecordDict, now: float, cfg: QuarantineConfig) -> bool:
    """Единое правило закрытия GRACE -> LIVE (AD-002(4)): нет pending и оба окна пусты."""
    prune_windows(record, now, cfg)
    return (
        record["landing_due_at"] is None
        and not record["fail_timestamps"]
        and not record["sparse_fail_timestamps"]
    )


def apply_grace_ok(rec: RecordDict, now: float, cfg: QuarantineConfig) -> bool:
    """Закрывает GRACE по серии успехов или опустевшим окнам, отменяя посадку."""
    rec["healthy_streak"] = int(rec.get("healthy_streak") or 0) + 1
    if rec["healthy_streak"] >= cfg.HEALTHY_STREAK_REQUIRED or can_close_grace(rec, now, cfg):
        reset_to_live(rec, reset_escalation=False)
        return True
    return False


def record_grace_failure(rec: RecordDict, now: float, cfg: QuarantineConfig) -> str | None:
    """Прерывает восстановление и учитывает ошибку в обоих окнах GRACE."""
    if rec["state"] == "LIVE":
        rec["state"] = "GRACE"
        rec["grace_started_at"] = now
    rec["healthy_streak"] = 0
    rec["fail_timestamps"].append(now)
    rec["sparse_fail_timestamps"].append(now)
    return evaluate_grace_trigger(rec, now, cfg)


def clear_grace_fields(record: RecordDict) -> None:
    """Гигиена GRACE/окон (AD-002(5))."""
    record["grace_started_at"] = None
    record["landing_due_at"] = None
    record["fail_timestamps"] = []
    record["sparse_fail_timestamps"] = []


def clear_probe_fields(record: RecordDict) -> None:
    """Полная очистка полей PROBE включая probe_extensions (AD-001(4), AD-005)."""
    record["amnesty_at"] = None
    record["probe_locked_until"] = None
    record["probe_attempted_at"] = None
    record["probe_count"] = 0
    record["probe_extensions"] = 0
    record["healthy_streak"] = 0


def reset_to_live(record: RecordDict, *, reset_escalation: bool) -> None:
    """Переводит запись в LIVE с полной очисткой всех временных полей."""
    record["state"] = "LIVE"
    record["quarantine_until"] = None
    if reset_escalation:
        record["escalation_level"] = 0
    clear_probe_fields(record)
    clear_grace_fields(record)
