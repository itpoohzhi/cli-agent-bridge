"""Unit tests for bounded shutdown budget in process_reaper.terminate_entries."""

from __future__ import annotations

import math
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.stdio_resident import process_pool, process_reaper
from core.stdio_resident.process_reaper import terminate_entries


def _make_entry(slot_id: str, *, pgid_dead: bool = True) -> SimpleNamespace:
    return SimpleNamespace(slot_id=slot_id, handle=SimpleNamespace(_pgid_dead=pgid_dead))


def test_terminate_entries_decreases_remaining_budget_across_slow_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    monkeypatch.setattr(process_reaper.time, "monotonic", lambda: now[0])
    entries = [_make_entry("slot-1"), _make_entry("slot-2"), _make_entry("slot-3")]
    total_timeout_s = 10.0
    start = now[0]
    received: list[float] = []
    remaining_at_call: list[float] = []

    def _slow_terminate(_entry: SimpleNamespace, grace_s: float) -> None:
        remaining = max(0.0, (start + total_timeout_s) - now[0])
        remaining_at_call.append(remaining)
        received.append(grace_s)
        now[0] += min(4.0, grace_s)

    first_error, failed = terminate_entries(
        entries,
        _slow_terminate,
        grace_s=10.0,
        reason="shutdown",
        logger=MagicMock(),
        total_budget_s=total_timeout_s,
    )

    assert first_error is None
    assert failed == []
    assert received == pytest.approx([10.0, 6.0, 2.0])
    assert received[0] > received[1] > received[2]
    assert all(grace <= rem for grace, rem in zip(received, remaining_at_call))
    assert (now[0] - start) <= total_timeout_s


def test_terminate_entries_wall_clock_bounded_with_three_slow_adapters() -> None:
    entries = [_make_entry("slot-1"), _make_entry("slot-2"), _make_entry("slot-3")]
    total_timeout_s = 0.18
    received: list[float] = []
    after_prev_elapsed: list[float] = []
    started = time.monotonic()

    def _slow_terminate(_entry: SimpleNamespace, grace_s: float) -> None:
        received.append(grace_s)
        time.sleep(min(0.08, max(0.0, grace_s)))
        after_prev_elapsed.append(time.monotonic() - started)

    first_error, failed = terminate_entries(
        entries,
        _slow_terminate,
        grace_s=10.0,
        reason="shutdown",
        logger=MagicMock(),
        total_budget_s=total_timeout_s,
    )
    elapsed = time.monotonic() - started

    assert first_error is None
    assert failed == []
    assert len(received) == 3
    assert received[0] == pytest.approx(total_timeout_s)
    assert received[1] < received[0]
    assert received[2] <= received[1]
    assert received[1] <= max(0.0, total_timeout_s - after_prev_elapsed[0]) + 0.02
    assert received[2] <= max(0.0, total_timeout_s - after_prev_elapsed[1]) + 0.02
    assert elapsed < total_timeout_s + 0.25


def test_terminate_entries_exhausted_budget_clamps_to_zero_without_skipping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [50.0]
    monkeypatch.setattr(process_reaper.time, "monotonic", lambda: now[0])
    entries = [_make_entry("slot-1"), _make_entry("slot-2"), _make_entry("slot-3")]
    calls: list[tuple[str, float]] = []

    def _overshooting_terminate(entry: SimpleNamespace, grace_s: float) -> None:
        calls.append((entry.slot_id, grace_s))
        if entry.slot_id == "slot-1":
            now[0] += 6.0

    first_error, failed = terminate_entries(
        entries,
        _overshooting_terminate,
        grace_s=10.0,
        reason="shutdown",
        logger=MagicMock(),
        total_budget_s=5.0,
    )

    assert first_error is None
    assert failed == []
    assert [slot for slot, _ in calls] == ["slot-1", "slot-2", "slot-3"]
    assert [grace for _, grace in calls] == pytest.approx([5.0, 0.0, 0.0])


def test_terminate_entries_per_entry_grace_caps_below_total_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [10.0]
    monkeypatch.setattr(process_reaper.time, "monotonic", lambda: now[0])
    entries = [_make_entry("slot-1"), _make_entry("slot-2"), _make_entry("slot-3")]
    received: list[float] = []

    def _slow_terminate(_entry: SimpleNamespace, grace_s: float) -> None:
        received.append(grace_s)
        now[0] += grace_s

    terminate_entries(
        entries,
        _slow_terminate,
        grace_s=2.0,
        reason="shutdown",
        logger=MagicMock(),
        total_budget_s=5.0,
    )

    assert received == pytest.approx([2.0, 2.0, 1.0])
    assert now[0] == pytest.approx(15.0)


def test_terminate_entries_default_signature_preserves_per_entry_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [20.0]
    monkeypatch.setattr(process_reaper.time, "monotonic", lambda: now[0])
    entries = [_make_entry("slot-1"), _make_entry("slot-2"), _make_entry("slot-3")]
    received: list[float] = []

    def _slow_terminate(_entry: SimpleNamespace, grace_s: float) -> None:
        received.append(grace_s)
        now[0] += grace_s

    first_error, failed = terminate_entries(
        entries,
        _slow_terminate,
        4.0,
        "shutdown",
        MagicMock(),
    )

    assert first_error is None
    assert failed == []
    assert received == pytest.approx([4.0, 4.0, 4.0])
    assert (now[0] - 20.0) == pytest.approx(12.0)


def test_terminate_entries_non_finite_total_budget_clamps_to_zero() -> None:
    entries = [_make_entry("slot-1"), _make_entry("slot-2")]
    for budget in (math.nan, math.inf, -math.inf):
        received: list[float] = []
        terminate_entries(
            entries,
            lambda _entry, grace_s: received.append(grace_s),
            grace_s=5.0,
            reason="shutdown",
            logger=MagicMock(),
            total_budget_s=budget,
        )
        assert received == [0.0, 0.0]


def test_process_pool_shutdown_passes_total_budget_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = process_pool.ResidentProcessPool.__new__(process_pool.ResidentProcessPool)
    pool._cv = process_pool.threading.Condition()
    pool._stop_event = process_pool.threading.Event()
    pool._maint_thread = None
    pool._closed = False
    pool._config = SimpleNamespace(shutdown_timeout_s=3.5, cancel_grace_s=1.0)
    entry = SimpleNamespace(
        slot_id="slot-1",
        lease_id=None,
        state=process_pool.SlotState.READY,
        dead=False,
        zc_home_root=None,
        handle=SimpleNamespace(_pgid_dead=True),
    )
    pool._slots = {"slot-1": entry}
    pool._transition = lambda _e, _ev: None
    pool._terminate = lambda _e, _g: None
    pool._join_maintenance = lambda *_a, **_kw: None
    pool._cleanup_zc_home = lambda *_a, **_kw: None

    captured_budgets: list[float | None] = []

    def _fake_terminate_entries(_entries, _fn, _grace, _reason, _logger, total_budget_s=None):
        captured_budgets.append(total_budget_s)
        return None, []

    monkeypatch.setattr(process_pool, "terminate_entries", _fake_terminate_entries)
    pool.shutdown()
    assert captured_budgets == [pytest.approx(3.5)]


def test_terminate_entries_preserves_error_and_failed_tracking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StdioProcessTerminated(Exception):
        pass

    now = [0.0]
    monkeypatch.setattr(process_reaper.time, "monotonic", lambda: now[0])
    entries = [
        _make_entry("slot-1"),
        _make_entry("slot-2"),
        _make_entry("slot-3", pgid_dead=False),
    ]
    logger = MagicMock()
    received: list[float] = []

    def _flaky_terminate(entry: SimpleNamespace, grace_s: float) -> None:
        received.append(grace_s)
        if entry.slot_id == "slot-1":
            now[0] += 1.5
            raise StdioProcessTerminated("gone")
        if entry.slot_id == "slot-2":
            now[0] += 1.5
            raise RuntimeError("boom")
        now[0] += min(2.0, grace_s)

    first_error, failed = terminate_entries(
        entries,
        _flaky_terminate,
        grace_s=4.0,
        reason="shutdown",
        logger=logger,
        total_budget_s=4.0,
    )

    assert isinstance(first_error, StdioProcessTerminated)
    assert [entry.slot_id for entry in failed] == ["slot-1", "slot-2", "slot-3"]
    assert logger.exception.call_count == 1
    assert received == pytest.approx([4.0, 2.5, 1.0])


def test_terminate_entries_empty_and_non_positive_budgets() -> None:
    logger = MagicMock()
    assert terminate_entries([], MagicMock(), 5.0, "shutdown", logger) == (None, [])

    entries = [_make_entry("slot-1"), _make_entry("slot-2")]
    for budget in (0.0, -2.5):
        received: list[float] = []
        terminate_entries(
            entries,
            lambda _entry, grace_s: received.append(grace_s),
            grace_s=5.0,
            reason="shutdown",
            logger=logger,
            total_budget_s=budget,
        )
        assert received == [0.0, 0.0]
