"""Чистая request-bound лиза пробы со скользящим heartbeat (AD-003).

Без I/O, без os.environ и без чтения часов: все метки времени передаёт вызывающий.
Лиза привязана к ``probe_request_id``; ``heartbeat_probe`` продлевает
``probe_locked_until`` до ``last_activity + cfg.PROBE_LOCK_SECONDS`` только пока
между активностями не прошло больше ``idle_timeout_s`` (скользящее окно простоя).
Старые записи без новых ключей читаются через ``.get`` и трактуются как «лиза без владельца».
"""

from __future__ import annotations

from .config import QuarantineConfig
from .models import RecordDict


def _lease_until(now: float, cfg: QuarantineConfig) -> float:
    return now + float(cfg.PROBE_LOCK_SECONDS)


def bind_probe(rec: RecordDict, request_id: str, now: float, cfg: QuarantineConfig) -> None:
    """Привязывает лизу пробы к request_id и стартует окно активности."""
    rec["probe_request_id"] = request_id
    rec["probe_last_activity_at"] = now
    rec["probe_locked_until"] = _lease_until(now, cfg)


def is_idle_expired(rec: RecordDict, now: float, idle_timeout_s: float | None) -> bool:
    """True, если с последней активности прошло больше idle_timeout_s (None — без ограничения)."""
    last = rec.get("probe_last_activity_at")
    if idle_timeout_s is None or last is None:
        return False
    return now - last > idle_timeout_s


def owns_lease(rec: RecordDict, request_id: str) -> bool:
    """True, если лиза принадлежит именно этому request_id."""
    return rec.get("probe_request_id") == request_id


def heartbeat_probe(
    rec: RecordDict,
    request_id: str,
    now: float,
    cfg: QuarantineConfig,
    idle_timeout_s: float | None = None,
) -> bool:
    """Продлевает лизу полезной активностью; False — чужой request_id или окно простоя истекло."""
    if not owns_lease(rec, request_id) or is_idle_expired(rec, now, idle_timeout_s):
        return False
    rec["probe_last_activity_at"] = now
    rec["probe_locked_until"] = _lease_until(now, cfg)
    return True


def release_probe(rec: RecordDict, request_id: str, reason: str) -> bool:
    """Снимает лизу только при совпадении request_id (reason — для журнала вызывающего)."""
    if not reason or not owns_lease(rec, request_id):
        return False
    rec["probe_request_id"] = None
    rec["probe_last_activity_at"] = None
    rec["probe_locked_until"] = None
    if int(rec.get("healthy_streak", 0)) == 0:
        rec["probe_attempted_at"] = None  # F-018: явный релиз не должен давать ложный PROBE_TIMEOUT_ESCALATED
    return True


def lease_expired(rec: RecordDict, now: float, idle_timeout_s: float | None = None) -> bool:
    """True, если лиза просрочена по probe_locked_until либо по окну простоя."""
    locked_until = rec.get("probe_locked_until")
    if locked_until is None:
        return False
    return now >= locked_until or is_idle_expired(rec, now, idle_timeout_s)


def accepts_probe_event(
    rec: RecordDict, request_id: str, now: float, idle_timeout_s: float | None = None
) -> bool:
    """Событие source='probe' принимается только от владельца живой лизы."""
    return owns_lease(rec, request_id) and not lease_expired(rec, now, idle_timeout_s)
