"""Регрессионные тесты Cycle 3: F-001 (min-age+per-row+0600 карантин), F-101 (unlink OSError), F-106 (dropped_events), F-002/F-003 NB."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import core.request_telemetry as rt
from core.request_telemetry import RequestTelemetryStore
from core.telemetry_spool import (
    SpoolWriter,
    is_pid_alive,
    parse_segment_meta,
    resolve_spool_config,
)
from core.telemetry_spool_common import (
    _prune_candidates,
    _try_unlink_ingested,
    list_segments,
    prune_ingested_segments,
)
from core.telemetry_spool_quarantine import QUARANTINE_NAME, write_quarantine_rows


def _open_store(
    tmp_path: Path, name: str, *, force_sqlite: bool | None = None, **extra: Any
) -> tuple[RequestTelemetryStore, Path]:
    if force_sqlite is False:
        pytest.importorskip("duckdb")
    spool_dir = tmp_path / name / "spool"
    store = RequestTelemetryStore(
        str(tmp_path / name / "bridge_telemetry.duckdb"),
        force_sqlite=bool(force_sqlite),
        autostart=False,
        enabled=True,
        spool_dir=str(spool_dir),
        **extra,
    )
    expected_engine = "sqlite3" if force_sqlite or rt.duckdb is None else "duckdb"
    assert store.ensure_open() and store.engine == expected_engine
    return store, spool_dir


def _dead_pid() -> int:
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    proc.wait(timeout=10)
    assert proc.returncode == 0 and not is_pid_alive(proc.pid)
    return proc.pid


def _write_ids(spool_dir: Path, source: str, rids: tuple[str, ...]) -> None:
    cfg = resolve_spool_config({"spool_dir": str(spool_dir), "spool_enabled": True})
    writer = SpoolWriter(source, cfg)
    for rid in rids:
        assert writer.write_event({"request_id": rid, "status_code": 200})


def _patch_conditional_insert(
    store: RequestTelemetryStore,
    monkeypatch: pytest.MonkeyPatch,
    fail_pred: Any,
) -> None:
    real_insert = store._insert

    def _wrapped(batch: list[tuple[Any, ...]]) -> None:
        if fail_pred(batch):
            raise RuntimeError("injected db failure")
        real_insert(batch)

    monkeypatch.setattr(store, "_insert", _wrapped)


def test_f001_transient_outage_over_retries_within_min_age_drops_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-001(a): >3 сбойных тиков внутри poison_min_age_s (mock clock, 0 sleep) -> 0 потерь, полное восстановление."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock, blocked = {"t": 100.0}, {"on": True}
    store, spool_dir = _open_store(
        tmp_path,
        "transient-age",
        spool_poison_max_retries=3,
        spool_poison_min_age_s=5.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        _write_ids(spool_dir, "agy-9887", ("tr-0", "tr-1", "tr-2"))
        _patch_conditional_insert(store, monkeypatch, lambda _b: blocked["on"])
        for ts in (100.0, 100.5, 101.0, 102.0, 103.5, 104.9):
            clock["t"] = ts
            assert store.flush() == 0
            snap = store.spool_status()
            assert snap["spool_poison_skipped"] == 0
            assert snap["spool_poison_dropped_rows"] == 0
            assert store._stats["dropped_events"] == 0
            assert not (spool_dir / QUARANTINE_NAME).exists()

        blocked["on"] = False
        clock["t"] = 104.95
        assert store.flush() == 3
        payload = store.get_telemetry_payload()
        assert (
            payload["summary"]["total_requests"],
            payload["dropped_events"],
            payload["spool_status"]["spool_lag_bytes"],
            payload["spool_status"]["spool_poison_dropped_rows"],
        ) == (3, 0, 0, 0)
    finally:
        store.close()


def test_f001_elapsed_over_min_age_but_below_max_retries_drops_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-001(a): даже при elapsed >= min_age_s, пока attempts < poison_max_retries, дропа нет."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock, blocked = {"t": 10.0}, {"on": True}
    store, spool_dir = _open_store(
        tmp_path,
        "slow-retries",
        spool_poison_max_retries=3,
        spool_poison_min_age_s=5.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        _write_ids(spool_dir, "agy-9887", ("sr-1",))
        _patch_conditional_insert(store, monkeypatch, lambda _b: blocked["on"])
        assert store.flush() == 0
        clock["t"] = 25.0
        assert store.flush() == 0
        assert store._stats["dropped_events"] == 0
        blocked["on"] = False
        assert store.flush() == 1
        assert store.get_telemetry_payload()["summary"]["total_requests"] == 1
    finally:
        store.close()


def _assert_mixed_quarantine_result(
    store: RequestTelemetryStore, spool_dir: Path
) -> None:
    snap = store.spool_status()
    assert (
        snap["spool_poison_skipped"],
        snap["spool_poison_dropped_rows"],
        snap["spool_ingested"],
        snap["spool_lag_bytes"],
    ) == (1, 1, 3, 0)
    payload = store.get_telemetry_payload()
    assert store._stats["dropped_events"] == 1
    assert payload["dropped_events"] == 1 and payload["summary"]["dropped_events"] == 1
    assert {r["request_id"] for r in payload["recent_requests"]} == {
        "valid-1",
        "valid-2",
        "after-valid-3",
    }
    qpath = spool_dir / QUARANTINE_NAME
    assert qpath.is_file() and (qpath.stat().st_mode & 0o777) == 0o600
    qrows = [json.loads(ln) for ln in qpath.read_text(encoding="utf-8").splitlines()]
    assert [r["request_id"] for r in qrows] == ["poison-mid"]


@pytest.mark.parametrize("force_sqlite", [False, True])
def test_f001_f106_mixed_batch_per_row_isolation_quarantine_and_dropped_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_sqlite: bool
) -> None:
    """F-001(b,c) + F-106: смешанный батч спасает валидные строки, карантинит poison в 0o600 и инкрементит dropped_events."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock = {"t": 500.0}
    store, spool_dir = _open_store(
        tmp_path,
        f"mixed-{int(force_sqlite)}",
        force_sqlite=force_sqlite,
        batch_size=3,
        spool_poison_max_retries=3,
        spool_poison_min_age_s=5.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        _write_ids(
            spool_dir,
            "claude-9881",
            ("valid-1", "poison-mid", "valid-2", "after-valid-3"),
        )
        _patch_conditional_insert(
            store, monkeypatch, lambda b: any(r[0] == "poison-mid" for r in b)
        )
        for ts in (500.0, 502.0, 504.0):
            clock["t"] = ts
            assert store.flush() == 0
        assert store._stats["dropped_events"] == 0
        assert not (spool_dir / QUARANTINE_NAME).exists()

        clock["t"] = 505.0
        assert store.flush() == 3
        _assert_mixed_quarantine_result(store, spool_dir)
    finally:
        store.close()


def test_f001_quarantine_bounded_size_and_io_error_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-001(b): карантин ограничен по размеру (0o600), а сбой I/O при записи карантина не роняет ингест."""
    spool_dir = tmp_path / "qbound"
    rows = [{"request_id": f"p-{i}", "payload": "z" * 80} for i in range(10)]
    qpath = spool_dir / QUARANTINE_NAME
    w1 = write_quarantine_rows(str(spool_dir), rows, max_bytes=256)
    assert 0 < w1 == len(qpath.read_text(encoding="utf-8").splitlines()) < len(rows)
    assert qpath.stat().st_size <= 256 and (qpath.stat().st_mode & 0o777) == 0o600
    assert write_quarantine_rows(str(spool_dir), rows, max_bytes=256) == w1

    monkeypatch.setattr(
        "core.telemetry_spool_quarantine.write_600",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("ro-fs")),
    )
    assert (
        write_quarantine_rows(str(spool_dir), [{"request_id": "ro"}], max_bytes=256)
        == 0
    )


def test_f101_unlink_permission_error_preserves_offset_and_avoids_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-101: PermissionError при os.unlink сохраняет offset и не даёт дубли в DuckDB на следующих flush."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    store, spool_dir = _open_store(tmp_path, "unlink-eperm")
    try:
        spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        seg = spool_dir / f"spool-agy-9887-{_dead_pid()}-000000.ndjson"
        lines = b"".join(
            f'{{"_spool_id":"u-{i}","request_id":"u-{i}","status_code":200}}\n'.encode()
            for i in (1, 2)
        )
        seg.write_bytes(lines)
        os.chmod(seg, 0o600)

        def _raise(exc: Exception) -> Any:
            def _fn(_p: str) -> None:
                raise exc

            return _fn

        with monkeypatch.context() as mp:
            mp.setattr(os, "unlink", _raise(PermissionError("EPERM")))
            assert store.flush(max_batches=4) == 2
            assert seg.exists() and seg.name in store._spool._offsets
            assert store.flush(max_batches=4) == 0 and store.flush(max_batches=4) == 0
        p = store.get_telemetry_payload()
        assert (
            p["summary"]["total_requests"],
            p["spool_status"]["spool_ingested"],
        ) == (2, 2)
        assert p["spool_status"]["spool_lag_bytes"] == 0

        offsets = {seg.name: (seg.stat().st_ino, seg.stat().st_size)}
        with monkeypatch.context() as mp:
            mp.setattr(os, "unlink", _raise(FileNotFoundError("gone")))
            assert _try_unlink_ingested(str(spool_dir), seg.name, offsets, True) is True
        assert seg.name not in offsets
    finally:
        store.close()


def test_f002_f003_nb_huge_pid_no_overflow_and_numeric_gen_sort(tmp_path: Path) -> None:
    """F-002 NB + F-003/F-102 NB: огромный PID не бросает OverflowError; gen сортируется численно (10 > 9)."""
    huge_pid = 10**20
    assert is_pid_alive(huge_pid) is False and is_pid_alive(1 << 31) is False
    assert parse_segment_meta(f"spool-src-{huge_pid}-0.ndjson") is None
    assert parse_segment_meta(f"spool-src-{1 << 31}-0.ndjson") is None

    spool_dir = tmp_path / "hygiene"
    spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    bad_seg = spool_dir / f"spool-src-{huge_pid}-0.ndjson"
    bad_seg.write_bytes(b"")
    os.chmod(bad_seg, 0o600)
    assert prune_ingested_segments(str(spool_dir), {}, mutate_offsets=True) == 0

    live_pid = os.getpid()
    seg9, seg10 = f"spool-agy-{live_pid}-9.ndjson", f"spool-agy-{live_pid}-10.ndjson"
    for name in (seg10, seg9):
        p = spool_dir / name
        p.write_bytes(b"{}\n")
        os.chmod(p, 0o600)
    assert list_segments(str(spool_dir))[:2] == [seg9, seg10]
    assert _prune_candidates([seg10, seg9]) == [seg9]
