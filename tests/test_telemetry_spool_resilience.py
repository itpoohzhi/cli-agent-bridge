"""Регрессионные тесты устойчивости спула: F-001 (dead-PID prune/reap/fairness) и F-002 (anti-HOL poison)."""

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
    SpoolIngester,
    SpoolWriter,
    is_pid_alive,
    parse_segment_meta,
    resolve_spool_config,
)


def _spawn_dead_pid() -> int:
    """Получить гарантированно завершившийся PID через короткий подпроцесс."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    proc.wait(timeout=10)
    assert proc.returncode == 0 and not is_pid_alive(proc.pid)
    return proc.pid


def _write_dead_segment(spool_dir: Path, source: str, pid: int, lines: bytes) -> Path:
    spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    seg = spool_dir / f"spool-{source}-{pid}-000000.ndjson"
    seg.write_bytes(lines)
    os.chmod(seg, 0o600)
    return seg


def _open_spool_store(
    tmp_path: Path, name: str, **extra: Any
) -> tuple[RequestTelemetryStore, Path]:
    spool_dir = tmp_path / name / "spool"
    store = RequestTelemetryStore(
        str(tmp_path / name / "bridge_telemetry.duckdb"),
        autostart=False,
        enabled=True,
        spool_dir=str(spool_dir),
        **extra,
    )
    want = "duckdb" if rt.duckdb is not None else "sqlite3"
    assert store.ensure_open() and store.engine == want
    return store, spool_dir


def test_pid_liveness_and_segment_meta_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_pid_alive(os.getpid()) is True
    assert is_pid_alive(0) is False and is_pid_alive(-5) is False
    assert is_pid_alive(_spawn_dead_pid()) is False

    def _perm_denied(_pid: int, _sig: int) -> None:
        raise PermissionError("EPERM means process exists")

    monkeypatch.setattr(os, "kill", _perm_denied)
    assert is_pid_alive(424242) is True

    assert parse_segment_meta("spool-claude-p-9881-12345-000007.ndjson") == (
        "claude-p-9881",
        12345,
        7,
    )
    for bad in (
        "spool-weird.ndjson",
        "spool-src-0-000000.ndjson",
        "spool-src-abc-000000.ndjson",
        "other-src-12-000000.ndjson",
    ):
        assert parse_segment_meta(bad) is None


def test_f001_twelve_plus_bridge_restarts_prune_dead_pids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-001: 14 рестартов суб-мостов при max_files=4 — dead-PID сегменты прунятся, поток не останавливается."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    store, spool_dir = _open_spool_store(tmp_path, "restarts", spool_max_files=4)
    try:
        restarts = 14
        for idx in range(restarts):
            ev = {
                "_spool_id": f"r-{idx}",
                "request_id": f"restart-{idx}",
                "model": "claude-sonnet",
                "backend_id": "agy",
                "status_code": 200,
                "bridge_source": "agy-9887",
            }
            _write_dead_segment(
                spool_dir,
                "agy-9887",
                _spawn_dead_pid(),
                (json.dumps(ev) + "\n").encode(),
            )
            assert store.flush() == 1
        snap = store.spool_status()
        assert snap["spool_ingested"] == restarts and snap["spool_segments"] == 0
        assert snap["spool_overflow"] is False and snap["spool_lag_bytes"] == 0
        assert snap["spool_errors"] == 0 and not list(spool_dir.glob("spool-*.ndjson"))
        assert store.get_telemetry_payload()["summary"]["total_requests"] == restarts
    finally:
        store.close()


def test_f001_writer_reaps_ingested_dead_segments_before_overflow(
    tmp_path: Path,
) -> None:
    """F-001(c): SpoolWriter чистит вычитанные dead-PID сегменты до отказа по max_files."""
    spool_dir = tmp_path / "writer-reap"
    cfg = resolve_spool_config(
        {"spool_dir": str(spool_dir), "spool_max_files": 2, "spool_enabled": True}
    )
    segs = []
    for i in range(2):
        raw = (
            json.dumps({"_spool_id": f"d-{i}", "request_id": f"d-{i}"}) + "\n"
        ).encode()
        segs.append(_write_dead_segment(spool_dir, "old-9881", _spawn_dead_pid(), raw))
    ckpt = {s.name: {"ino": s.stat().st_ino, "offset": s.stat().st_size} for s in segs}
    ckpt_file = spool_dir / ".spool_checkpoint.json"
    ckpt_file.write_text(json.dumps(ckpt), encoding="utf-8")
    os.chmod(ckpt_file, 0o600)

    writer = SpoolWriter("new-9887", cfg)
    assert writer.write_event({"request_id": "fresh-after-dead"}) is True
    assert writer.counters()["dropped_overflow"] == 0
    assert len(list(spool_dir.glob("spool-*.ndjson"))) == 1


def test_f001_dead_pid_torn_trailing_line_reaped_and_pruned(tmp_path: Path) -> None:
    """F-001(b): оборванная строка без \\n у мёртвого PID репается (+spool_errors), offset доходит до EOF и файл удаляется."""
    spool_dir = tmp_path / "torn-spool"
    cfg = resolve_spool_config({"spool_dir": str(spool_dir), "spool_enabled": True})
    raw = (
        b'{"_spool_id":"ok-1","request_id":"good-before-crash"}\n'
        b'{"_spool_id":"torn-1","request_id":"half-written-no-nl'
    )
    seg = _write_dead_segment(spool_dir, "muse-9886", _spawn_dead_pid(), raw)
    seg2 = _write_dead_segment(
        spool_dir, "muse-9886", _spawn_dead_pid(), b'{"partial":true'
    )

    ingester = SpoolIngester(cfg)
    seen: list[str] = []
    written = ingester.ingest_batches(
        lambda evs: seen.extend(e["request_id"] for e in evs) or len(evs), 50
    )
    assert written == 1 and seen == ["good-before-crash"]
    assert not seg.exists() and not seg2.exists()
    snap = ingester.status_snapshot()
    assert (snap["spool_errors"], snap["spool_lag_bytes"], snap["spool_segments"]) == (
        2,
        0,
        0,
    )


def test_f001_fair_source_cap_prevents_starvation_and_exposes_overflow(
    tmp_path: Path,
) -> None:
    """F-001(c): один шумный источник не съедает весь max_files и не морит голодом другой источник."""
    spool_dir = tmp_path / "fair-spool"
    cfg = resolve_spool_config(
        {
            "spool_dir": str(spool_dir),
            "spool_max_file_bytes": 180,
            "spool_max_files": 6,
            "spool_max_line_bytes": 512,
            "spool_enabled": True,
        }
    )
    noisy, quiet = SpoolWriter("noisy-9881", cfg), SpoolWriter("quiet-9887", cfg)
    for i in range(25):
        noisy.write_event({"request_id": f"noisy-{i}", "user_agent": "x" * 60})
    assert noisy.counters()["dropped_overflow"] > 0
    assert len(list(spool_dir.glob("spool-noisy-9881-*.ndjson"))) == 3

    snap = SpoolIngester(cfg).status_snapshot()
    assert snap["spool_overflow"] is True and snap["spool_segments"] == 3
    assert quiet.write_event({"request_id": "quiet-1", "turn_id": "tq-1"}) is True
    assert quiet.counters()["dropped_overflow"] == 0


def test_f002_transient_db_failure_recovers_without_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-002: транзиентный сбой БД возвращает None -> ретраится на следующем flush и восстанавливается без потерь."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    store, spool_dir = _open_spool_store(
        tmp_path, "transient", spool_poison_max_retries=3
    )
    try:
        cfg = resolve_spool_config({"spool_dir": str(spool_dir), "spool_enabled": True})
        writer = SpoolWriter("agy-9887", cfg)
        assert writer.write_event({"request_id": "t-1", "status_code": 200})
        assert writer.write_event({"request_id": "t-2", "status_code": 200})
        real_insert, attempts = store._insert, {"n": 0}

        def _flaky_insert(batch: list[tuple[Any, ...]]) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient duckdb busy")
            real_insert(batch)

        monkeypatch.setattr(store, "_insert", _flaky_insert)
        assert store.flush() == 0
        mid = store.spool_status()
        assert (mid["spool_db_failures"], mid["spool_poison_skipped"]) == (1, 0)
        assert mid["spool_lag_bytes"] > 0

        assert store.flush() == 2
        after = store.spool_status()
        assert (
            after["spool_ingested"],
            after["spool_db_failures"],
            after["spool_poison_skipped"],
            after["spool_lag_bytes"],
        ) == (2, 1, 0, 0)
    finally:
        store.close()


def _patch_poison_insert(
    store: RequestTelemetryStore, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    real_insert = store._insert

    def _poison_insert(batch: list[tuple[Any, ...]]) -> None:
        if any(row[0] == bad_id for row in batch):
            raise ValueError("deterministic poison constraint")
        real_insert(batch)

    monkeypatch.setattr(store, "_insert", _poison_insert)


def _assert_poison_final(store: RequestTelemetryStore) -> None:
    f = store.spool_status()
    assert (
        f["spool_db_failures"],
        f["spool_poison_skipped"],
        f["spool_poison_dropped_rows"],
        f["spool_ingested"],
        f["spool_lag_bytes"],
    ) == (3, 1, 1, 1, 0)
    p = store.get_telemetry_payload()
    assert p["dropped_events"] == 1
    assert [r["request_id"] for r in p["recent_requests"]] == ["good-after-poison"]


def test_f002_zero_write_and_poison_batch_do_not_hol_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-002/F-001: 0-write коммитится сразу; poison-батч карантинится после retries+min_age без HOL-stall."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock = {"t": 100.0}
    store, spool_dir = _open_spool_store(
        tmp_path,
        "poison",
        batch_size=1,
        spool_poison_max_retries=3,
        spool_poison_min_age_s=5.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        cfg = resolve_spool_config({"spool_dir": str(spool_dir), "spool_enabled": True})
        writer = SpoolWriter("claude-9881", cfg)
        assert writer.write_event({"request_id": "zero-filtered", "status_code": 200})
        real_rows = store._rows
        monkeypatch.setattr(store, "_rows", lambda _evs: [])
        assert store.flush() == 0 and store.spool_status()["spool_lag_bytes"] == 0
        assert store.spool_status()["spool_db_failures"] == 0
        monkeypatch.setattr(store, "_rows", real_rows)
        assert writer.write_event({"request_id": "poison-row", "status_code": 200})
        _patch_poison_insert(store, monkeypatch, "poison-row")
        assert store.flush() == 0 and store.spool_status()["spool_db_failures"] == 1
        assert writer.write_event(
            {"request_id": "good-after-poison", "status_code": 200}
        )
        clock["t"] = 102.0
        assert store.flush() == 0 and store.spool_status()["spool_db_failures"] == 2
        clock["t"] = 105.0
        assert store.flush() == 1
        _assert_poison_final(store)
    finally:
        store.close()
