"""Чистое решение о рестарте хаба: allow/deny по фактам (REQ-010, AD-008, CD-006).

Модуль без побочных эффектов: никакого окружения процесса, файловых локов,
подпроцессов и launchctl (BND-008). Факты собирает вызывающий слой, здесь
только решение и payload audit-события, совместимый с
``core.drain_response.format_drain_event`` (ключ ``event`` + скалярные поля).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = [
    "AUDIT_EVENT_NAME",
    "REASON_ACTIVE_TURNS",
    "REASON_ACTIVE_UNKNOWN",
    "REASON_FORCE_PREFIX",
    "REASON_IDLE",
    "REASON_NO_LOCK",
    "REASON_UNREACHABLE",
    "RestartDecision",
    "RestartFacts",
    "decide_restart",
    "restart_audit_event",
]

AUDIT_EVENT_NAME = "restart_decision"

REASON_IDLE = "idle"
REASON_UNREACHABLE = "hub_unreachable"
REASON_NO_LOCK = "no_lock"
REASON_ACTIVE_UNKNOWN = "active_unknown"
REASON_ACTIVE_TURNS = "active_turns"
REASON_FORCE_PREFIX = "force_override_"


@dataclass(frozen=True, slots=True)
class RestartFacts:
    """Наблюдаемые факты: доступность хаба, число активных ходов, force и lock.

    ``active=None`` означает «неизвестно» — трактуется fail-closed.
    """

    reachable: bool
    active: int | None
    force: bool
    lock_held: bool


@dataclass(frozen=True, slots=True)
class RestartDecision:
    """Вердикт: разрешён ли рестарт и машиночитаемая причина."""

    allowed: bool
    reason: str


def _deny_reason(facts: RestartFacts) -> str | None:
    """Первая причина отказа по приоритету или ``None``, если рестарт безопасен."""
    if not facts.reachable:
        return REASON_UNREACHABLE
    if not facts.lock_held:
        return REASON_NO_LOCK
    if facts.active is None:
        return REASON_ACTIVE_UNKNOWN
    if facts.active > 0:
        return REASON_ACTIVE_TURNS
    return None


def decide_restart(facts: RestartFacts) -> RestartDecision:
    """Fail-closed решение: deny при активных ходах/недоступности/без lock.

    ``force=True`` переопределяет deny, но причина фиксирует override,
    чтобы вызывающий слой обязан был записать audit.
    """
    deny = _deny_reason(facts)
    if deny is None:
        return RestartDecision(allowed=True, reason=REASON_IDLE)
    if facts.force:
        return RestartDecision(allowed=True, reason=f"{REASON_FORCE_PREFIX}{deny}")
    return RestartDecision(allowed=False, reason=deny)


def restart_audit_event(facts: RestartFacts, decision: RestartDecision) -> dict[str, Any]:
    """Audit-payload решения (чистая функция входов, без времени/pid/env)."""
    return {
        "event": AUDIT_EVENT_NAME,
        "allowed": decision.allowed,
        "reason": decision.reason,
        "force": facts.force,
        "active": facts.active,
        "reachable": facts.reachable,
        "lock_held": facts.lock_held,
    }
