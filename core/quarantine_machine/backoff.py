"""Расчёт эскалации и экспоненциального backoff строго из QuarantineConfig (AD-003, AD-012)."""

from __future__ import annotations

import math

from .config import QuarantineConfig


def clamp_level(level: int, cfg: QuarantineConfig) -> int:
    """Ограничивает уровень эскалации диапазоном [0, cfg.ESCALATION_MAX]."""
    return max(0, min(level, cfg.ESCALATION_MAX))


def next_escalation_level(level: int, cfg: QuarantineConfig) -> int:
    """Увеличивает уровень эскалации на 1 с ограничением cfg.ESCALATION_MAX."""
    return clamp_level(level + 1, cfg)


def quarantine_duration(level: int, cfg: QuarantineConfig) -> float:
    """T_q(level) = min(BACKOFF_BASE_SECONDS * 2^level, BACKOFF_CAP_SECONDS)."""
    clamped = clamp_level(level, cfg)
    raw = float(cfg.BACKOFF_BASE_SECONDS) * float(2**clamped)
    return min(raw, float(cfg.BACKOFF_CAP_SECONDS))


def quota_duration(seconds: float, cfg: QuarantineConfig) -> float:
    """Ограничивает quota_reset_seconds диапазоном [QUOTA_RESET_MIN_SECONDS, MAX]."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise ValueError("quota_reset_seconds must be a finite number")
    if not math.isfinite(seconds):
        raise ValueError("quota_reset_seconds must be finite")
    lo = float(cfg.QUOTA_RESET_MIN_SECONDS)
    hi = float(cfg.QUOTA_RESET_MAX_SECONDS)
    return max(lo, min(float(seconds), hi))
