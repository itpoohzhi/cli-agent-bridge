"""Мультипроцессный тест NDJSON-спула суб-мостов -> единый DuckDB-писатель хаба (0 lock split-brain, 0 orphan PIDs)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from core.request_telemetry import RequestTelemetryStore
from core.telemetry_bridge_emit import BridgeTelemetryEmitter
from core.telemetry_spool import SpoolIngester, SpoolWriter, resolve_spool_config
from core.telemetry_sql import sanitize_scalar, scan_bound

_ROOT = Path(__file__).resolve().parent.parent
_WRITER_SNIPPET = """
import json, sys, time
from core.telemetry_bridge_emit import BridgeTelemetryEmitter
src, spool_dir, count = sys.argv[1], sys.argv[2], int(sys.argv[3])
em = BridgeTelemetryEmitter(src, cfg={"spool_dir": spool_dir, "spool_max_file_bytes": 4096, "spool_max_files": 32}, enabled=True)
ok = 0
for i in range(count):
    ev = {
        "request_id": f"{src}-{i}", "model": "claude-sonnet", "backend_id": src,
        "status_code": 200, "stream": False, "ts_epoch": time.time(),
        "turn_id": f"turn-{src}-{i}", "canon_version": "v1",
        "history_digest_prefix": f"hd{i:04x}", "fallback_count": i % 2,
        "retry_count": 1 if i % 3 == 0 else 0, "hash_mismatch_count": 1 if i % 5 == 0 else 0,
        "user_agent": f"bridge Bearer secret_{src}_{i}",
    }
    ok += int(em.emit(ev))
print(json.dumps({"ok": ok, "status": em.status_snapshot()}))
"""


def _kill_pgid(pgid: int) -> None:
    if pgid <= 1 or pgid == os.getpgrp():
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _spawn_writer(source: str, spool_dir: Path, count: int) -> subprocess.Popen[str]:
    env = {**os.environ, "PYTHONPATH": str(_ROOT), "BRIDGE_TELEMETRY_BRIDGES": "1"}
    return subprocess.Popen(
        [sys.executable, "-c", _WRITER_SNIPPET, source, str(spool_dir), str(count)],
        cwd=str(_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _assert_multiprocess_payload(
    payload: dict[str, Any],
    db_path: Path,
    spool_dir: Path,
    sources: tuple[str, ...],
    per_worker: int,
) -> None:
    expected_total = len(sources) * per_worker
    assert (payload["engine"], payload["split_store"], payload["dropped_events"]) == (
        "duckdb",
        False,
        0,
    )
    assert not db_path.with_suffix(".sqlite3").exists()
    assert payload["summary"]["total_requests"] == expected_total
    assert payload["spool_status"] == {
        "enabled": True,
        "spool_ingested": expected_total,
        "spool_errors": 0,
        "spool_lag_bytes": 0,
        "spool_segments": 0,
        "spool_overflow": False,
        "spool_db_failures": 0,
        "spool_poison_skipped": 0,
        "spool_poison_dropped_rows": 0,
        "spool_quarantine_errors": 0,
    }
    assert list(spool_dir.glob("spool-*.ndjson")) == []
    assert payload["summary"]["fallback_count"] == len(sources) * (per_worker // 2)
    assert payload["summary"]["retry_count"] == len(sources) * ((per_worker + 2) // 3)
    assert payload["summary"]["hash_mismatch_count"] == len(sources) * (
        (per_worker + 4) // 5
    )
    rows = payload["recent_requests"]
    assert {r["bridge_source"] for r in rows} == set(sources)
    assert len({r["turn_id"] for r in rows}) == expected_total
    assert "secret_" not in json.dumps(rows)
    assert (spool_dir.stat().st_mode & 0o777) == 0o700
    assert all((p.stat().st_mode & 0o777) == 0o600 for p in spool_dir.iterdir())


def test_multiprocess_spool_to_single_duckdb_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("duckdb")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    db_path = tmp_path / "hub" / "bridge_telemetry.duckdb"
    spool_dir = tmp_path / "hub" / "spool"
    sources, per_worker = ("claude-p-9881", "agy-9887", "muse-9886"), 25
    procs: list[subprocess.Popen[str]] = []
    store = RequestTelemetryStore(
        str(db_path),
        autostart=True,
        enabled=True,
        flush_interval_ms=20,
        batch_size=32,
        spool_dir=str(spool_dir),
    )
    try:
        assert store.ensure_open() and store.engine == "duckdb"
        procs = [_spawn_writer(src, spool_dir, per_worker) for src in sources]
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            assert proc.returncode == 0, err
            assert json.loads(out.strip().splitlines()[-1])["ok"] == per_worker
        store.flush()
        _assert_multiprocess_payload(
            store.get_telemetry_payload(limit=200),
            db_path,
            spool_dir,
            sources,
            per_worker,
        )
    finally:
        store.close()
        for proc in procs:
            if proc.poll() is None:
                _kill_pgid(proc.pid)
                proc.wait(timeout=5)
    assert [proc.pid for proc in procs if _pid_alive(proc.pid)] == []


def test_bridge_emitter_disabled_by_default_and_redacts_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BRIDGE_TELEMETRY_BRIDGES", raising=False)
    spool_dir = tmp_path / "spool"
    emitter = BridgeTelemetryEmitter("agy-9887", cfg={"spool_dir": str(spool_dir)})
    assert emitter.is_enabled() is False
    assert emitter.emit({"request_id": "off-1", "turn_id": "t-off"}) is False
    assert not spool_dir.exists()
    assert emitter.status_snapshot()["dropped_disabled"] == 1

    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    assert emitter.is_enabled() is True
    assert (
        emitter.emit(
            {
                "request_id": "sec-1",
                "turn_id": "t-sec",
                "user_agent": "Bearer TOPSECRET99 sk-abcdef123456",
                "error_type": "api_key=MYKEY777",
                "messages": [{"role": "user", "content": "PROMPT_NEVER_STORED"}],
            }
        )
        is True
    )
    files = list(spool_dir.glob("spool-*.ndjson"))
    assert len(files) == 1 and (files[0].stat().st_mode & 0o777) == 0o600
    raw_text = files[0].read_text(encoding="utf-8")
    for forbidden in (
        "TOPSECRET99",
        "sk-abcdef123456",
        "MYKEY777",
        "PROMPT_NEVER_STORED",
    ):
        assert forbidden not in raw_text
    assert "[REDACTED]" in raw_text


def test_spool_rotation_and_overflow(tmp_path: Path) -> None:
    spool_dir = tmp_path / "rot-spool"
    cfg = resolve_spool_config(
        {
            "spool_dir": str(spool_dir),
            "spool_max_file_bytes": 260,
            "spool_max_files": 2,
            "spool_max_line_bytes": 512,
            "spool_enabled": True,
        }
    )
    writer = SpoolWriter("zen-9888", cfg)
    assert (
        writer.write_event({"request_id": "too-big", "user_agent": "x" * 700}) is False
    )
    assert writer.counters()["dropped_oversize"] == 1
    dropped = sum(
        not writer.write_event({"request_id": f"fill-{i}", "turn_id": f"tf-{i}"})
        for i in range(14)
    )
    assert dropped > 0 and writer.counters()["dropped_overflow"] == dropped
    assert len(list(spool_dir.glob("spool-*.ndjson"))) == 2


def test_spool_partial_corrupt_dedup_and_restart(tmp_path: Path) -> None:
    spool_dir = tmp_path / "edge-spool"
    cfg = resolve_spool_config({"spool_dir": str(spool_dir), "spool_enabled": True})
    writer = SpoolWriter("zen-9888", cfg)
    assert writer.write_event({"_spool_id": "dup-1", "request_id": "r1"}) is True
    assert writer.write_event({"_spool_id": "dup-1", "request_id": "r1-dup"}) is True
    seg = sorted(spool_dir.glob("spool-*.ndjson"))[-1]
    with open(seg, "ab") as handle:
        handle.write(b"{corrupt json line\n")
        handle.write(b'{"request_id": "partial-no-newline"')
    ingester = SpoolIngester(cfg)
    seen: list[str] = []
    assert (
        ingester.ingest_batches(
            lambda evs: seen.extend(e["request_id"] for e in evs) or len(evs), 50
        )
        == 1
    )
    assert seen == ["r1"]
    snap = ingester.status_snapshot()
    assert snap["spool_errors"] == 1
    assert snap["spool_lag_bytes"] == len(b'{"request_id": "partial-no-newline"')
    with open(seg, "ab") as handle:
        handle.write(b', "turn_id": "t-final"}\n')
    restarted = SpoolIngester(cfg)
    after: list[str] = []
    assert (
        restarted.ingest_batches(
            lambda evs: after.extend(e["request_id"] for e in evs) or len(evs), 50
        )
        == 1
    )
    assert (
        after == ["partial-no-newline"]
        and restarted.status_snapshot()["spool_lag_bytes"] == 0
    )


def test_f008_scan_bound_safety_invariant_and_emitter_redaction(tmp_path: Path) -> None:
    """F-008: scan_len >= max_len безусловно даже при redact_scan_factor<=0 и redact_scan_min<=0."""
    assert (scan_bound(160, 0, 0), scan_bound(160, -2, -50), scan_bound(0, 0, 0)) == (
        160,
        160,
        0,
    )
    near_limit = "x" * 115 + " Bearer NEAR_LIMIT_SECRET_99"
    for bad_scan in (0, 10, -5):
        cleaned = sanitize_scalar(near_limit, max_len=160, scan_len=bad_scan)
        assert "[REDACTED]" in cleaned and "NEAR_LIMIT_SECRET_99" not in cleaned
    for label, factor, floor in (("zero", 0, 0), ("negative", -3, -20)):
        sdir = tmp_path / f"spool-{label}"
        cfg = {
            "spool_dir": str(sdir),
            "max_field_len": 160,
            "redact_scan_factor": factor,
            "redact_scan_min": floor,
        }
        em = BridgeTelemetryEmitter("agy-9887", cfg=cfg, enabled=True)
        assert em._scan_len >= em._max_len == 160
        assert em.emit(
            {
                "request_id": f"sec-{label}",
                "user_agent": "p" * 115 + " sk-nearlimitSecret999",
                "error_type": "e" * 120 + " api_key=MISCFG_LEAK_77",
            }
        )
        raw = sorted(sdir.glob("spool-*.ndjson"))[0].read_text(encoding="utf-8")
        assert "sk-nearlimitSecret999" not in raw and "MISCFG_LEAK_77" not in raw
        assert "[REDACTED]" in raw
