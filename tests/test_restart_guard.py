"""RED-тесты pure-решения restart/drain: `core.restart_guard` (W0-05, REQ-010, AD-008, CD-006).

Контракт (ещё не реализован — тесты падают по отсутствию модуля):
- ``RestartFacts(reachable, active, force, lock_held)`` — frozen/slots dataclass;
- ``decide_restart(facts) -> RestartDecision`` с полями ``allowed: bool`` и ``reason: str``;
- ``restart_audit_event(facts, decision) -> dict[str, Any]`` — payload, совместимый
  с ``core.drain_response.format_drain_event`` (ключ ``event`` + скалярные поля).
Модуль чистый: без ``os.environ`` / ``fcntl`` / ``subprocess`` / ``launchctl``.
"""
from __future__ import annotations

import ast
import dataclasses
from pathlib import Path
from typing import Any

import pytest

from core.drain_response import format_drain_event
from core.restart_guard import (
    RestartFacts,
    decide_restart,
    restart_audit_event,
)

_GUARD_PATH = Path(__file__).resolve().parent.parent / "core" / "restart_guard.py"
_FORBIDDEN_IMPORTS = frozenset({"fcntl", "subprocess"})
_ACTIVE_SAMPLE = 3  # синтетическая фикстура: любое число активных ходов > 0


def _facts(**overrides: Any) -> RestartFacts:
    """Строит «идеальные» факты (idle, доступен, lock взят, без force) с переопределениями."""
    base: dict[str, Any] = {"reachable": True, "active": 0, "force": False, "lock_held": True}
    base.update(overrides)
    return RestartFacts(**base)


# --- allow при idle -----------------------------------------------------------------


def test_allow_when_idle_reachable_and_locked() -> None:
    """active == 0, хаб доступен, lock взят → restart разрешён без force."""
    decision = decide_restart(_facts())
    assert decision.allowed is True
    assert isinstance(decision.reason, str) and decision.reason


# --- deny: активные ходы / недоступность / нет lock / неизвестно ---------------------


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"active": _ACTIVE_SAMPLE}, id="active_turns"),
        pytest.param({"active": 1}, id="single_active_turn"),
        pytest.param({"reachable": False, "active": None}, id="unreachable"),
        pytest.param({"reachable": False}, id="unreachable_with_stale_active"),
        pytest.param({"lock_held": False}, id="no_coordination_lock"),
        pytest.param({"active": None}, id="active_unknown_fail_closed"),
    ],
)
def test_deny_without_force(overrides: dict[str, Any]) -> None:
    """Без force любой небезопасный факт → deny с непустой причиной."""
    decision = decide_restart(_facts(**overrides))
    assert decision.allowed is False
    assert isinstance(decision.reason, str) and decision.reason


def test_deny_reasons_distinguish_causes() -> None:
    """Причины отказа различимы: активные ходы, недоступность и отсутствие lock."""
    reasons = {
        decide_restart(_facts(active=_ACTIVE_SAMPLE)).reason,
        decide_restart(_facts(reachable=False, active=None)).reason,
        decide_restart(_facts(lock_held=False)).reason,
    }
    assert len(reasons) == 3


def test_all_unsafe_facts_together_still_deny() -> None:
    """Совокупность всех негативных фактов без force — по-прежнему deny."""
    facts = _facts(reachable=False, active=_ACTIVE_SAMPLE, lock_held=False)
    assert decide_restart(facts).allowed is False


# --- force: override + audit --------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"active": _ACTIVE_SAMPLE}, id="active_turns"),
        pytest.param({"reachable": False, "active": None}, id="unreachable"),
        pytest.param({"lock_held": False}, id="no_coordination_lock"),
    ],
)
def test_force_overrides_deny_and_is_audited(overrides: dict[str, Any]) -> None:
    """force=True разрешает restart, но audit-событие обязано зафиксировать override."""
    facts = _facts(force=True, **overrides)
    decision = decide_restart(facts)
    assert decision.allowed is True
    event = restart_audit_event(facts, decision)
    assert event["force"] is True
    assert event["allowed"] is True
    assert event["reason"] == decision.reason


def test_force_reason_differs_from_clean_allow() -> None:
    """Принудительный allow отличим от штатного allow по причине (наблюдаемость)."""
    clean = decide_restart(_facts())
    forced = decide_restart(_facts(force=True, active=_ACTIVE_SAMPLE))
    assert forced.reason != clean.reason


# --- audit payload ------------------------------------------------------------------


def test_audit_event_carries_facts_and_decision_on_deny() -> None:
    """Audit при deny содержит факты решения и вердикт, force=False."""
    facts = _facts(active=_ACTIVE_SAMPLE)
    decision = decide_restart(facts)
    event = restart_audit_event(facts, decision)
    assert isinstance(event, dict)
    assert event["allowed"] is False
    assert event["force"] is False
    assert event["active"] == _ACTIVE_SAMPLE
    assert event["reachable"] is True
    assert event["lock_held"] is True
    assert event["reason"] == decision.reason


def test_audit_event_is_format_drain_event_compatible() -> None:
    """Payload (ключ ``event`` + скалярные поля) форматируется в одну строку drain-лога.

    ``format_drain_event`` оставляет только поля из ``ALLOWED_EVENT_FIELDS`` (``active``,
    ``reason``, ...), поэтому факт force обязан читаться из строки через ``reason``/событие.
    """
    facts = _facts(force=True, active=_ACTIVE_SAMPLE)
    decision = decide_restart(facts)
    event = restart_audit_event(facts, decision)
    name = event["event"]
    assert isinstance(name, str) and name
    fields = {key: value for key, value in event.items() if key != "event"}
    line = format_drain_event(name, fields)
    clean_facts = _facts()
    clean_event = restart_audit_event(clean_facts, decide_restart(clean_facts))
    clean_line = format_drain_event(
        clean_event["event"], {k: v for k, v in clean_event.items() if k != "event"}
    )
    assert "\n" not in line
    assert line.startswith(name.split()[0])
    assert f"active={_ACTIVE_SAMPLE}" in line
    assert "reason=" in line
    assert line != clean_line


def test_audit_event_is_pure_function_of_inputs() -> None:
    """Одинаковые входы дают равные payload (без времени/pid/env внутри guard)."""
    facts = _facts(force=True, lock_held=False)
    decision = decide_restart(facts)
    assert restart_audit_event(facts, decision) == restart_audit_event(facts, decision)


# --- структура и чистота модуля -----------------------------------------------------


def test_restart_facts_is_frozen_slots_dataclass() -> None:
    """RestartFacts — неизменяемый dataclass со slots и ровно четырьмя полями контракта."""
    facts = _facts()
    assert dataclasses.is_dataclass(facts)
    assert not hasattr(facts, "__dict__")
    assert [f.name for f in dataclasses.fields(RestartFacts)] == ["reachable", "active", "force", "lock_held"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        facts.force = True  # type: ignore[misc]


def test_decide_restart_does_not_mutate_facts() -> None:
    """decide_restart/audit не меняют факты (чистота)."""
    facts = _facts(active=_ACTIVE_SAMPLE, force=True)
    before = dataclasses.asdict(facts)
    decision = decide_restart(facts)
    restart_audit_event(facts, decision)
    assert dataclasses.asdict(facts) == before


def test_guard_module_is_pure_no_env_fcntl_subprocess() -> None:
    """AST: в core/restart_guard.py нет os.environ, fcntl, subprocess (BND-008)."""
    tree = ast.parse(_GUARD_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    environ_uses: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Attribute) and node.attr == "environ":
            environ_uses.append(node.lineno)
    assert not imported & _FORBIDDEN_IMPORTS
    assert not environ_uses
