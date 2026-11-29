"""Unit tests for core.lossless_ack_policy (pure; no I/O, no sleeps)."""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core import lossless_ack_policy as ap  # noqa: E402
from core.lossless_delivery_policy import (  # noqa: E402
    CHUNK_ACK_TIMEOUT_BOUNDS,
    ENV_CHUNK_ACK_TIMEOUT_S,
    ENV_FINAL_TURN_IDLE_TIMEOUT_S,
    MAX_ACK_PHASE_DEADLINE_S,
    ack_phase_deadline_s,
)


def _plan(
    *,
    now: float = 100.0,
    idle: float = 10.0,
    phase_deadline: float = 400.0,
    **kw: object,
) -> ap.AckWaitPlan:
    return ap.AckWaitPlan.start(
        now=now,
        idle_window_s=idle,
        phase_deadline=phase_deadline,
        **kw,  # type: ignore[arg-type]
    )


# ---- AckWaitPlan -----------------------------------------------------------


def test_start_sets_initial_deadline_to_idle_window() -> None:
    plan = _plan()
    assert plan.ack_deadline == 110.0
    assert plan.per_ack_ceiling_s == 400.0  # capped by phase_deadline, not 100 + 600
    assert plan.phase_deadline == 400.0
    assert (plan.sliding_resets, plan.had_progress, plan.sliding_enabled) == (
        0,
        False,
        True,
    )


def test_sliding_off_ignores_phase_deadline_fixed_window() -> None:
    plan = _plan(now=500.0, idle=60.0, phase_deadline=400.0, sliding_enabled=False)
    now = 500.0
    assert plan.current_deadline() == now + 60.0
    assert plan.is_phase_exhausted(now) is False
    on = _plan(now=300.0, idle=60.0, phase_deadline=400.0)
    assert on.is_phase_exhausted(400.0) is True


def test_start_preserves_small_idle_window() -> None:
    plan = _plan(idle=0.2)
    assert plan.idle_window_s == 0.2
    assert plan.ack_deadline == pytest.approx(100.2)


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_start_invalid_idle_falls_back_to_lower_bound(bad: float) -> None:
    plan = _plan(idle=bad)
    assert plan.idle_window_s == CHUNK_ACK_TIMEOUT_BOUNDS[0]
    assert plan.ack_deadline == 100.0 + CHUNK_ACK_TIMEOUT_BOUNDS[0]


def test_start_clamped_by_phase_deadline() -> None:
    plan = _plan(idle=50.0, phase_deadline=105.0)
    assert plan.ack_deadline == 105.0
    assert plan.per_ack_ceiling_s == 105.0


def test_per_ack_max_is_capped_by_global_bound() -> None:
    plan = _plan(phase_deadline=10_000.0, per_ack_max_s=99_999.0)
    assert plan.per_ack_ceiling_s == 100.0 + CHUNK_ACK_TIMEOUT_BOUNDS[1]


def test_progress_line_slides_deadline_and_counts_reset() -> None:
    plan = _plan().on_progress(105.0, '{"type":"assistant"}')
    assert plan.ack_deadline == 115.0
    assert plan.sliding_resets == 1
    assert plan.had_progress is True
    assert plan.current_deadline() == 115.0


@pytest.mark.parametrize("blank", ["", "   ", "\n", "\t \r\n"])
def test_blank_line_does_not_extend_or_mark_progress(blank: str) -> None:
    plan = _plan()
    assert plan.on_progress(105.0, blank) is plan


def test_progress_without_line_counts_as_progress() -> None:
    plan = _plan().on_progress(104.0)
    assert (plan.ack_deadline, plan.sliding_resets) == (114.0, 1)


def test_repeated_progress_never_exceeds_per_ack_ceiling() -> None:
    plan = _plan(idle=10.0, phase_deadline=10_000.0, per_ack_max_s=30.0)
    for now in (105.0, 112.0, 120.0, 125.0, 129.0):
        plan = plan.on_progress(now, "x")
        assert plan.current_deadline() <= plan.per_ack_ceiling_s
    assert plan.ack_deadline == 130.0
    assert plan.per_ack_ceiling_s == 130.0


def test_progress_never_exceeds_phase_deadline() -> None:
    plan = _plan(idle=10.0, phase_deadline=118.0)
    plan = plan.on_progress(108.0, "x").on_progress(116.0, "x")
    assert plan.ack_deadline == 118.0
    assert plan.phase_deadline == 118.0
    assert plan.is_phase_exhausted(118.0) is True
    assert plan.is_phase_exhausted(117.99) is False


def test_non_extending_progress_does_not_count_reset() -> None:
    plan = _plan(idle=10.0, phase_deadline=10_000.0, per_ack_max_s=10.0)
    after = plan.on_progress(101.0, "x")
    assert after.sliding_resets == 0
    assert after.had_progress is True
    assert after.ack_deadline == plan.ack_deadline


def test_sliding_disabled_freezes_deadline_but_records_progress() -> None:
    plan = _plan(sliding_enabled=False)
    after = plan.on_progress(105.0, "x")
    assert after.ack_deadline == plan.ack_deadline == 110.0
    assert after.sliding_resets == 0
    assert after.had_progress is True


def test_sliding_disabled_ignores_blank_line() -> None:
    plan = _plan(sliding_enabled=False)
    assert plan.on_progress(105.0, " ") is plan


def test_plan_is_immutable() -> None:
    plan = _plan()
    with pytest.raises(dataclasses.FrozenInstanceError):
        plan.ack_deadline = 1.0  # type: ignore[misc]
    plan.on_progress(105.0, "x")
    assert plan.ack_deadline == 110.0


def test_is_progress_line() -> None:
    assert ap.is_progress_line("{}") is True
    assert ap.is_progress_line("  a ") is True
    assert ap.is_progress_line("") is False
    assert ap.is_progress_line(" \n") is False
    assert ap.is_progress_line(None) is False  # type: ignore[arg-type]
    assert ap.is_progress_line(b"x") is False  # type: ignore[arg-type]


# ---- compute_phase_deadline ------------------------------------------------


def test_compute_phase_deadline_matches_ack_phase_deadline() -> None:
    got = ap.compute_phase_deadline(
        phase_start=50.0, n_chunks=3, idle_window_s=20.0, kill_grace_s=2.0
    )
    assert got == 50.0 + ack_phase_deadline_s(3, 20.0, 2.0) == 112.0


def test_compute_phase_deadline_capped_at_ceiling() -> None:
    got = ap.compute_phase_deadline(phase_start=10.0, n_chunks=50, idle_window_s=300.0)
    assert got == 10.0 + MAX_ACK_PHASE_DEADLINE_S


def test_compute_phase_deadline_rejects_zero_chunks() -> None:
    with pytest.raises(ValueError):
        ap.compute_phase_deadline(phase_start=0.0, n_chunks=0, idle_window_s=1.0)


# ---- resolve_timeout_with_source ------------------------------------------


@pytest.mark.parametrize(
    ("env_raw", "cfg_raw", "expected"),
    [
        ("30", 45, (30.0, "env")),
        (None, "45", (45.0, "dynamic")),
        (None, None, (60.0, "default")),
        ("abc", 45, (45.0, "dynamic")),
        ("-5", "0", (60.0, "default")),
        ("nan", float("inf"), (60.0, "default")),
        (True, False, (60.0, "default")),
        ("", "", (60.0, "default")),
    ],
)
def test_timeout_source_priority(
    env_raw: object, cfg_raw: object, expected: tuple[float, str]
) -> None:
    assert (
        ap.resolve_timeout_with_source(env_raw, cfg_raw, 60.0, (1.0, 600.0)) == expected
    )


def test_timeout_clamped_to_bounds_keeps_source() -> None:
    assert ap.resolve_timeout_with_source("0.01", None, 60.0, (1.0, 600.0)) == (
        1.0,
        "env",
    )
    assert ap.resolve_timeout_with_source(None, "99999", 60.0, (1.0, 600.0)) == (
        600.0,
        "dynamic",
    )


def test_timeout_default_out_of_bounds_is_clamped() -> None:
    assert ap.resolve_timeout_with_source(None, None, 9999.0, (5.0, 1800.0)) == (
        1800.0,
        "default",
    )


# ---- resolve_timeouts_snapshot --------------------------------------------


def test_snapshot_defaults_and_json_serializable() -> None:
    snap = ap.resolve_timeouts_snapshot({})
    assert snap == {
        "chunk_ack_timeout_s": 60.0,
        "chunk_ack_timeout_source": "default",
        "chunk_ack_timeout_bounds_s": [1.0, 600.0],
        "final_turn_idle_timeout_s": 180.0,
        "final_turn_idle_timeout_source": "default",
        "final_turn_idle_timeout_bounds_s": [5.0, 1800.0],
        "ack_sliding_enabled": True,
        "failure_detail_enabled": True,
        "ack_phase_ceiling_s": 600.0,
        "resolution_order": ["env", "dynamic", "default"],
    }
    assert json.loads(json.dumps(snap)) == snap


def test_snapshot_env_beats_dynamic_with_sources() -> None:
    env = {ENV_CHUNK_ACK_TIMEOUT_S: "20", ENV_FINAL_TURN_IDLE_TIMEOUT_S: "bad"}
    cfg = {
        "lossless_chunk_ack_timeout_s": 99,
        "lossless_final_turn_idle_timeout_s": 240,
        "lossless_ack_sliding_enabled": False,
        "lossless_failure_detail_enabled": "no",
    }
    snap = ap.resolve_timeouts_snapshot(env, cfg)
    assert (snap["chunk_ack_timeout_s"], snap["chunk_ack_timeout_source"]) == (
        20.0,
        "env",
    )
    assert (
        snap["final_turn_idle_timeout_s"],
        snap["final_turn_idle_timeout_source"],
    ) == (240.0, "dynamic")
    assert snap["ack_sliding_enabled"] is False
    assert snap["failure_detail_enabled"] is False


def test_snapshot_clamps_to_bounds() -> None:
    snap = ap.resolve_timeouts_snapshot(
        {ENV_CHUNK_ACK_TIMEOUT_S: "0.1", ENV_FINAL_TURN_IDLE_TIMEOUT_S: "100000"}
    )
    assert snap["chunk_ack_timeout_s"] == 1.0
    assert snap["final_turn_idle_timeout_s"] == 1800.0
    assert snap["chunk_ack_timeout_source"] == "env"
    assert snap["final_turn_idle_timeout_source"] == "env"


def test_snapshot_does_not_read_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_CHUNK_ACK_TIMEOUT_S, "7")
    monkeypatch.setenv(ap.ENV_ACK_SLIDING_ENABLED, "0")
    snap = ap.resolve_timeouts_snapshot({})
    assert snap["chunk_ack_timeout_s"] == 60.0
    assert snap["ack_sliding_enabled"] is True
