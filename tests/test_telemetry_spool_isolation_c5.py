"""Регрессионные тесты Cycle 5: F-401/F-002 (all-poison multi-row), F-003 (mid-split outage), F-411 (zero-dup retry)."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from typing import Any

import pytest

from core.request_telemetry import RequestTelemetryStore
from core.telemetry_spool import SpoolWriter, resolve_spool_config
from core.telemetry_spool_quarantine import (
    QUARANTINE_NAME,
    PoisonRetryGate,
    QuarantineTarget,
    isolate_poison_batch,
)


def _open_store(
    tmp_path: Path, name: str, *, force_sqlite: bool = False, **extra: Any
) -> tuple[RequestTelemetryStore, Path]:
    if not force_sqlite:
        pytest.importorskip("duckdb")
    spool_dir = tmp_path / name / "spool"
    store = RequestTelemetryStore(
        str(tmp_path / name / "bridge_telemetry.duckdb"),
        force_sqlite=force_sqlite,
        autostart=False,
        enabled=True,
        spool_dir=str(spool_dir),
        **extra,
    )
    assert store.ensure_open() and store.engine == (
        "sqlite3" if force_sqlite else "duckdb"
    )
    return store, spool_dir


def _db_request_ids(store: RequestTelemetryStore) -> list[str]:
    with store._db_lock:
        rows = store._con.execute(
            "SELECT request_id FROM bridge_requests ORDER BY ts_epoch ASC, request_id ASC"
        ).fetchall()
    return [str(r[0]) for r in rows]


def _read_qrows(spool_dir: Path) -> list[dict[str, Any]]:
    qpath = spool_dir / QUARANTINE_NAME
    assert qpath.is_file() and (qpath.stat().st_mode & 0o777) == 0o600
    raw = qpath.read_bytes().decode("ascii")
    return [json.loads(line) for line in raw.splitlines()]


def _write_raw_segment(spool_dir: Path, source: str, lines: tuple[bytes, ...]) -> None:
    spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    seg = spool_dir / f"spool-{source}-{os.getpid()}-000000.ndjson"
    seg.write_bytes(b"".join(lines))
    os.chmod(seg, 0o600)


@pytest.mark.parametrize("force_sqlite", [False, True])
def test_f401_f002_all_poison_multi_row_with_healthy_db_quarantines_no_hol_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_sqlite: bool
) -> None:
    """F-401/F-002: multi-row all-poison батч при здоровой БД карантинится в 0o600 без HOL-залипания."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock = {"t": 10.0}
    store, spool_dir = _open_store(
        tmp_path,
        f"all-poison-{int(force_sqlite)}",
        force_sqlite=force_sqlite,
        batch_size=2,
        spool_poison_max_retries=2,
        spool_poison_min_age_s=3.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        assert store.is_db_healthy() is True
        _write_raw_segment(
            spool_dir,
            "agy-9887",
            (
                b'{"_spool_id":"p1","request_id":"bad-1","user_agent":"\\ud800","status_code":200}\n',
                b'{"_spool_id":"p2","request_id":"bad-2","user_agent":"\\ud800","status_code":200}\n',
                b'{"_spool_id":"g1","request_id":"after-good","status_code":200}\n',
            ),
        )
        assert store.flush() == 0
        assert not (spool_dir / QUARANTINE_NAME).exists()

        clock["t"] = 14.0
        assert store.flush() == 1
        snap = store.spool_status()
        assert (
            snap["spool_ingested"],
            snap["spool_poison_skipped"],
            snap["spool_poison_dropped_rows"],
            snap["spool_quarantine_errors"],
            snap["spool_lag_bytes"],
            store._stats["dropped_events"],
        ) == (1, 1, 2, 0, 0, 2)
        assert _db_request_ids(store) == ["after-good"]
        assert [r["request_id"] for r in _read_qrows(spool_dir)] == ["bad-1", "bad-2"]
    finally:
        store.close()


def _install_mid_split_fault(
    store: RequestTelemetryStore,
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, bool],
) -> None:
    real_insert = store._insert

    def _mid_split_insert(batch: list[tuple[Any, ...]]) -> None:
        if state["down"] or (state["fail_multi"] and len(batch) > 1):
            raise RuntimeError("injected db outage")
        real_insert(batch)
        if len(batch) == 1 and batch[0][0] == "mid-0":
            state["down"] = True

    monkeypatch.setattr(store, "_insert", _mid_split_insert)
    monkeypatch.setattr(store, "is_db_healthy", lambda: not state["down"])


@pytest.mark.parametrize("force_sqlite", [False, True])
def test_f003_mid_split_db_outage_no_false_quarantine_and_zero_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_sqlite: bool
) -> None:
    """F-003: сбой БД посреди _split_rows не карантинит row1 и не дублирует row0 после восстановления."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock, state = {"t": 100.0}, {"down": False, "fail_multi": True}
    store, spool_dir = _open_store(
        tmp_path,
        f"mid-split-{int(force_sqlite)}",
        force_sqlite=force_sqlite,
        batch_size=2,
        spool_poison_max_retries=2,
        spool_poison_min_age_s=2.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        cfg = resolve_spool_config({"spool_dir": str(spool_dir), "spool_enabled": True})
        writer = SpoolWriter("claude-9881", cfg)
        for rid in ("mid-0", "mid-1"):
            assert writer.write_event({"request_id": rid, "status_code": 200})
        _install_mid_split_fault(store, monkeypatch, state)

        assert store.flush() == 0
        clock["t"] = 103.0
        assert store.flush() == 1 and state["down"] is True
        assert _db_request_ids(store) == ["mid-0"]
        assert not (spool_dir / QUARANTINE_NAME).exists()
        assert store._stats["dropped_events"] == 0
        assert store.spool_status()["spool_lag_bytes"] > 0

        clock["t"] = 104.0
        assert store.flush() == 0 and _db_request_ids(store) == ["mid-0"]
        assert not (spool_dir / QUARANTINE_NAME).exists()

        state["down"], state["fail_multi"], clock["t"] = False, False, 105.0
        assert store.flush() == 1 and _db_request_ids(store) == ["mid-0", "mid-1"]
        snap = store.spool_status()
        assert (
            snap["spool_ingested"],
            snap["spool_poison_dropped_rows"],
            snap["spool_lag_bytes"],
            store._stats["dropped_events"],
        ) == (2, 0, 0, 0)
        assert not (spool_dir / QUARANTINE_NAME).exists()
    finally:
        store.close()


def _assert_quarantine_retry_ticks(
    store: RequestTelemetryStore,
    monkeypatch: pytest.MonkeyPatch,
    clock: dict[str, float],
) -> None:
    err_box: dict[str, Exception] = {"exc": PermissionError("EACCES")}
    io_ticks = (
        (53.0, PermissionError("EACCES"), 1),
        (54.0, OSError(errno.ENOSPC, "No space left on device"), 0),
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            "core.telemetry_spool_quarantine.write_600",
            lambda *_a, **_kw: (_ for _ in ()).throw(err_box["exc"]),
        )
        for idx, (ts, exc, expected_written) in enumerate(io_ticks, 1):
            err_box["exc"], clock["t"] = exc, ts
            assert store.flush() == expected_written
            assert _db_request_ids(store) == ["valid0"]
            s = store.spool_status()
            assert (
                s["spool_quarantine_errors"],
                s["spool_poison_skipped"],
                s["spool_poison_dropped_rows"],
                s["spool_ingested"],
                store._stats["dropped_events"],
            ) == (idx, 0, 0, 1, 0)
            assert s["spool_lag_bytes"] > 0


@pytest.mark.parametrize("force_sqlite", [False, True])
def test_f411_quarantine_io_error_retry_causes_zero_db_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_sqlite: bool
) -> None:
    """F-411: смешанный [valid0, poison1] при PermissionError/ENOSPC карантина вставляет valid0 ровно 1 раз."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock = {"t": 50.0}
    store, spool_dir = _open_store(
        tmp_path,
        f"zero-dup-{int(force_sqlite)}",
        force_sqlite=force_sqlite,
        batch_size=2,
        spool_poison_max_retries=2,
        spool_poison_min_age_s=2.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        _write_raw_segment(
            spool_dir,
            "agy-9887",
            (
                b'{"_spool_id":"v0","request_id":"valid0","status_code":200}\n',
                b'{"_spool_id":"p1","request_id":"poison1","user_agent":"\\ud800","status_code":200}\n',
            ),
        )
        assert store.flush() == 0 and _db_request_ids(store) == []
        _assert_quarantine_retry_ticks(store, monkeypatch, clock)

        clock["t"] = 55.0
        assert store.flush() == 0 and _db_request_ids(store) == ["valid0"]
        s_ok = store.spool_status()
        assert (
            s_ok["spool_quarantine_errors"],
            s_ok["spool_poison_skipped"],
            s_ok["spool_poison_dropped_rows"],
            s_ok["spool_ingested"],
            s_ok["spool_lag_bytes"],
            store._stats["dropped_events"],
        ) == (2, 1, 1, 1, 0, 1)
        assert [r["request_id"] for r in _read_qrows(spool_dir)] == ["poison1"]
    finally:
        store.close()


def test_c5_fallback_without_probe_and_poison_gate_single_hol_bound(
    tmp_path: Path,
) -> None:
    """Обратная совместимость при is_db_healthy=None, трактовка 0 как сбой и O(1)-граница PoisonRetryGate."""
    target = QuarantineTarget(str(tmp_path / "fb"), 4096)
    rows = [{"request_id": "a"}, {"request_id": "b"}]
    res_outage = isolate_poison_batch(rows, lambda _r: None, target, is_db_healthy=None)
    assert res_outage.systemic_outage is True and res_outage.quarantined == 0

    calls: list[str] = []

    def _write_zero_for_b(batch: list[dict[str, Any]]) -> int | None:
        rid = str(batch[0]["request_id"])
        calls.append(rid)
        return 0 if rid == "b" else 1

    saved_set: set[int] = {0}
    res_skip = isolate_poison_batch(
        rows,
        _write_zero_for_b,
        target,
        is_db_healthy=lambda: True,
        saved_indices=saved_set,
    )
    assert calls == ["b"] and saved_set == {0}
    assert (res_skip.saved, res_skip.poison, res_skip.quarantined) == (0, 1, 1)

    gate = PoisonRetryGate()
    k1, k2 = ("seg-1", 1, 0), ("seg-2", 2, 0)
    gate.record_failure(k1, 10.0, 2, 1.0)
    gate.mark_saved(k1, (0, 2))
    assert gate.saved_indices(k1) == frozenset({0, 2})
    gate.record_failure(k2, 12.0, 2, 1.0)
    assert (
        gate.saved_indices(k1) == frozenset() and gate.saved_indices(k2) == frozenset()
    )
    gate.mark_saved(k2, (1,))
    gate.clear()
    assert gate.saved_indices(k2) == frozenset()
