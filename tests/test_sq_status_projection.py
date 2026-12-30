"""Контракты статуса SQ и административной проекции карантина."""

from __future__ import annotations

import ast
import inspect
import json
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest

from core import model_penalty_sq, quarantine_projection, sq_health_owner
from core.model_penalty_sq import ModelPenaltySQ
from core.quarantine_projection import (
    PROBE_STALL_THRESHOLD_ENV,
    merge_v2_and_sq_entries,
    project_sq_admin_entry,
)
from core.runtime_env import bounded_int
from core.sq_health_owner import PairHealthOwner
from core.sq_policy import validate_policy_config
from core.sq_transition import PairHealthRecord
from core.sq_types import Decision, Effect, HealthState, PairKey

if TYPE_CHECKING:
    from collections.abc import Iterable

    from core.sq_composition import SlidingQuarantineRuntime

_UNTIL_S = 1_030.0
_MAX_PAIRS = 128
_REGEX_ROOTS = frozenset({"re", "regex"})


@dataclass
class _Clock:
    now_s: float = 1_000.0

    def time(self) -> float:
        return self.now_s


@dataclass
class _MemoryRuntime:
    """Связывает настоящий владелец SQ с часами, не запуская исполнителей проб."""

    owner: PairHealthOwner
    clock: _Clock
    effects: list[Effect] = field(default_factory=list[Effect])

    def _effects(self, effects: Iterable[Effect]) -> None:
        self.effects.extend(effects)

    def decide_route(self, model_id: str, transport_id: str) -> Decision:
        pair = PairKey(model_id, transport_id)
        now_s = self.clock.time()
        self._effects(self.owner.reconcile_expiries(now_s, 0, pair))
        return self.owner.decide(pair, now_s, 0)

    def as_runtime(self) -> SlidingQuarantineRuntime:
        """Предоставляет минимальный интерфейс SQ для проекции статуса."""
        return cast("SlidingQuarantineRuntime", self)


@pytest.fixture(name="clock")
def _clock_fixture(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(model_penalty_sq, "time", clock)
    monkeypatch.setattr(sq_health_owner, "time", clock)
    return clock


def _pair(index: int) -> PairKey:
    return PairKey(f"model-{index:03d}", "bridge")


def _make_runtime(clock: _Clock, *, tracked: int, non_live: int) -> _MemoryRuntime:
    config = replace(validate_policy_config(None), enabled=True, max_pairs=_MAX_PAIRS)
    owner = PairHealthOwner(config)
    owner.restore_records(tuple(
        PairHealthRecord(
            pair=_pair(index),
            epoch=0,
            state=HealthState.QUARANTINED if index < non_live else HealthState.LIVE,
            quarantine_until_s=_UNTIL_S if index < non_live else 0.0,
        )
        for index in range(tracked)
    ))
    return _MemoryRuntime(owner, clock)


@pytest.mark.parametrize("offset_s", [-0.001, 0.0, 0.001])
def test_sq_status_matches_owner_without_probe_at_ttl_boundary(
    clock: _Clock, offset_s: float,
) -> None:
    """RATCHET-SQ-PROBE-001: истечение TTL не открывает маршрут без пробы."""
    gate = _make_runtime(clock, tracked=1, non_live=1)
    pair = _pair(0)
    clock.now_s = _UNTIL_S + offset_s

    status = ModelPenaltySQ().status(gate.as_runtime(), pair, pair.model_id)
    decision = gate.owner.decide(pair, clock.time(), 0)
    remaining = status["remaining_cooldown"]
    assert isinstance(remaining, float)
    assert decision.allow is False
    assert status["is_penalized"] is (not decision.allow)
    assert "retry_after_s" not in status
    if offset_s < 0.0:
        assert remaining == pytest.approx(0.001)
    else:
        assert remaining == 0.0
        # Наивная подмена признака карантина таймером меняет ответ.
        assert (remaining > 0.0) != (not decision.allow)


@pytest.mark.parametrize(
    ("is_penalized", "remaining", "state", "detail", "phase"),
    [
        (False, 0.0, "LIVE", "", "live"),
        (True, 0.0, "QUARANTINED", "capacity_exhausted", "capacity_exhausted"),
        (True, 0.0, "HARD_EXCLUDE_UNVERIFIED", "", "hard_excluded"),
        (True, 0.0, "INVALID_KEY", "", "hard_excluded"),
        (True, 1.0, "QUARANTINED", "", "timed_hold"),
        (True, 1.0, "PROBING", "", "timed_hold"),
        (True, 0.0, "PROBING", "", "probe_in_flight"),
        (True, 0.0, "QUARANTINED", "", "awaiting_recovery"),
    ],
)
def test_sq_admin_projection_distinguishes_recovery_phases(
    is_penalized: bool, remaining: float, state: str, detail: str, phase: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PROBE_STALL_THRESHOLD_ENV, raising=False)
    entry: dict[str, object] = project_sq_admin_entry(
        {"is_penalized": is_penalized, "remaining_cooldown": remaining},
        now_s=_UNTIL_S, state=state, last_detail=detail,
    )
    assert entry["recovery_phase"] == phase


def _project_expired(overdue_s: float, probe_ready: bool | None) -> dict[str, object]:
    return project_sq_admin_entry(
        {
            "is_penalized": True,
            "remaining_cooldown": 0.0,
            "penalized_until": _UNTIL_S,
        },
        now_s=_UNTIL_S + overdue_s,
        state="QUARANTINED",
        probe_ready=probe_ready,
    )


@pytest.mark.parametrize("raw_threshold", ["invalid", "-1", "999999", "60"])
def test_sq_probe_stall_threshold_uses_bounded_int(
    monkeypatch: pytest.MonkeyPatch, raw_threshold: str,
) -> None:
    monkeypatch.setenv(PROBE_STALL_THRESHOLD_ENV, raw_threshold)
    threshold = bounded_int(
        {PROBE_STALL_THRESHOLD_ENV: raw_threshold},
        PROBE_STALL_THRESHOLD_ENV, 300, 30, 86_400,
    )
    with patch.object(quarantine_projection, "bounded_int", wraps=bounded_int) as parse:
        before = _project_expired(threshold - 0.001, probe_ready=True)
        at = _project_expired(float(threshold), probe_ready=True)

    assert parse.call_count == 2
    assert before["recovery_overdue_s"] == round(threshold - 0.001, 3)
    assert at["recovery_overdue_s"] == float(threshold)
    assert before["probe_stalled"] is False
    assert at["probe_stalled"] is True


@pytest.mark.parametrize(("ready", "stalled"), [(None, False), (True, False), (False, True)])
def test_sq_probe_readiness_distinguishes_unknown_from_blocked(
    monkeypatch: pytest.MonkeyPatch, ready: bool | None, stalled: bool,
) -> None:
    """На границе TTL неготовность пробы важна даже без просрочки."""
    monkeypatch.delenv(PROBE_STALL_THRESHOLD_ENV, raising=False)
    entry = _project_expired(0.0, probe_ready=ready)
    assert entry["cooldown_expired"] is True
    assert entry["recovery_overdue_s"] == 0.0
    assert entry["probe_ready"] is ready
    assert entry["probe_stalled"] is stalled


@pytest.mark.parametrize(
    ("tracked", "non_live", "at_capacity"),
    [(128, 128, True), (128, 127, False), (127, 127, False)],
)
def test_sq_admin_snapshot_is_read_only_and_reports_capacity(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch,
    tracked: int, non_live: int, at_capacity: bool,
) -> None:
    """[F-17] Снимок просроченных записей не запускает согласование и эффекты."""
    monkeypatch.delenv(PROBE_STALL_THRESHOLD_ENV, raising=False)
    runtime = _make_runtime(clock, tracked=tracked, non_live=non_live)
    clock.now_s = _UNTIL_S + 1.0
    owner = runtime.owner
    before = owner.snapshots()
    with (
        patch.object(owner, "snapshot_records_readonly", wraps=owner.snapshot_records_readonly) as read,
        patch.object(owner, "reconcile_expiries", wraps=owner.reconcile_expiries) as reconcile,
        patch.object(runtime, "decide_route", wraps=runtime.decide_route) as decide,
        patch.object(runtime, "_effects") as effects,
    ):
        entries, sq_capacity = ModelPenaltySQ().admin_snapshot_entries(
            runtime.as_runtime(), clock.time(),
        )
        read.assert_called_once_with()
        reconcile.assert_not_called()
        decide.assert_not_called()
        effects.assert_not_called()

    assert owner.snapshots() == before
    assert len(entries) == non_live
    assert entries[0]["recovery_phase"] == "awaiting_recovery"
    assert sq_capacity == {
        "tracked_pairs": tracked,
        "max_pairs": _MAX_PAIRS,
        "non_live_pairs": non_live,
        "at_capacity": at_capacity,
    }


def test_v2_and_sq_merge_preserves_sq_only_routes() -> None:
    """[F-18] При совпадении ключа сохраняется v2, отсутствующие пары добавляются."""
    v2 = {"key": "Model-A|bridge", "engine": "v2"}
    overlap = {"model": " model-a|BRIDGE ", "engine": "sq"}
    sq_only = {"key": "model-a|alternate", "engine": "sq"}
    sq_duplicate = {"key": " MODEL-A|ALTERNATE ", "engine": "sq"}
    merged = merge_v2_and_sq_entries([v2], [overlap, sq_only])
    assert merged == [v2, sq_only]
    merged_with_duplicate = merge_v2_and_sq_entries([v2], [overlap, sq_only, sq_duplicate])
    assert len(merged_with_duplicate) == 2
    assert merged_with_duplicate[0] == v2
    assert merged_with_duplicate[1] in (sq_only, sq_duplicate)


def test_sq_admin_snapshot_json_stays_within_budget(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PROBE_STALL_THRESHOLD_ENV, raising=False)
    runtime = _make_runtime(clock, tracked=_MAX_PAIRS, non_live=_MAX_PAIRS)
    entries, sq_capacity = ModelPenaltySQ().admin_snapshot_entries(
        runtime.as_runtime(), clock.time(),
    )
    assert len(entries) == _MAX_PAIRS
    assert len({entry["key"] for entry in entries}) == _MAX_PAIRS
    payload = {"penalized_models": entries, "sq_capacity": sq_capacity}
    assert len(json.dumps(payload, allow_nan=False).encode("utf-8")) < 262_144


def _regex_import_bindings(tree: ast.AST) -> set[str]:
    bindings: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bindings.update(a.asname or r for a in node.names if (r := a.name.split(".", 1)[0]) in _REGEX_ROOTS)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".", 1)[0] in _REGEX_ROOTS:
            bindings.update(a.asname or a.name for a in node.names)
    return bindings


def test_sq_status_hot_path_avoids_review_regex_and_file_io() -> None:
    tree = ast.parse(inspect.getsource(model_penalty_sq))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ModelPenaltySQ")
    forbidden = {"next_review_after_s", "open", *_REGEX_ROOTS, *_regex_import_bindings(tree)}
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    for name in ("status", "_read_state"):
        assert not _regex_import_bindings(methods[name])
        seen = {n.id if isinstance(n, ast.Name) else n.attr for n in ast.walk(methods[name]) if isinstance(n, (ast.Name, ast.Attribute))}
        assert not (seen & forbidden), (name, seen & forbidden)


def test_sq_expiry_docstring_names_probe_ratchet() -> None:
    doc = inspect.getdoc(PairHealthOwner.reconcile_expiries)
    assert doc is not None and "Явно завершает" not in doc and "RATCHET-SQ-PROBE-001" in doc


def test_v2_plus_sq_delegates_parity_and_non_live_count(monkeypatch, tmp_path) -> None:
    """Проверяет v2+SQ проекцию LIVE-пары с quota hold и счётчик non_live_pairs."""
    from types import SimpleNamespace
    import core.quarantine_v2_adapter as qv2
    from core.sq_transition import PairHealthRecord
    from core.sq_types import ConfigSnapshot, HealthState, PairKey
    now, pair = 1_700_000_000.0, PairKey("m-live-hold", "agy")
    tracker = qv2.QuarantineV2Tracker(qv2.QuarantineV2Settings.from_env({"BRIDGE_QUARANTINE_V2_STATE_DIR": str(tmp_path)}), clock=lambda: now)
    for respect in (True, False):
        owner = PairHealthOwner(ConfigSnapshot(enabled=True, respect_quota_signal=respect))
        owner.restore_records((PairHealthRecord(pair=pair, state=HealthState.LIVE, quota_hold_until_s=now + 60.0),))
        fake_rt = SimpleNamespace(owner=owner, _config=owner._config, is_enabled=lambda: True, decide_route=lambda m, t, now_s=None, _o=owner: _o.decide(PairKey(m, t), now if now_s is None else now_s, 0))
        monkeypatch.setattr(qv2, "get_runtime", lambda _rt=fake_rt: _rt)
        payload = tracker.get_quarantine_payload()
        assert payload["sq_capacity"]["non_live_pairs"] == 0
        rows = payload["penalized_models"]
        assert (len(rows) == 1 and rows[0]["model"] == pair.model_id and rows[0]["key"] == f"{pair.model_id}|{pair.transport_id}") if respect else rows == []
