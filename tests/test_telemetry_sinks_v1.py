"""Контрактные тесты telemetry sink-адаптеров: протокол, tail-scan recovery, статусы и allowlist."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from core.cli_usage_sink import (
    CLI_USAGE_ALLOWLIST,
    ENABLED_ENV,
    MAX_SINK_LINE_BYTES,
    CliUsageSink,
    CliUsageSinkAdapter,
)
from core.telemetry_contracts import EventRecordLike, SegmentKey, SinkAdapterProtocol, SinkName, SinkState
from core.telemetry_fanout import TelemetryFanoutCoordinator
from core.telemetry_spool_ingest import SegmentBatch
from core.usage_log import UsageLogSinkAdapter, create_usage_log_writer, tail_scan_event_ids


def _usage_event(idx: int, **extra: Any) -> dict[str, Any]:
    return {
        "event_id": f"ev-{idx:03d}", "request_id": f"req-{idx:03d}", "ts_epoch": 1_760_000_000.0 + idx,
        "model": "gpt-5", "backend_id": "agy", "route_mode": "passthrough", "status_code": 200,
        "total_ms": 12.5, "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
        "usage_present": True, **extra,
    }


def _cli_event(idx: int, **extra: Any) -> dict[str, Any]:
    key = "event_id" if idx % 2 == 0 else "request_id"
    return {
        key: f"cli-{idx:03d}", "model": "claude-x", "route": "cli-direct",
        "prompt_tokens": 10 + idx, "completion_tokens": 4, "total_tokens": 14 + idx,
        "usage_present": True, **extra,
    }


def _jsonl_records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_sink_adapters_conform_to_protocol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENABLED_ENV, "1")
    usage_writer = create_usage_log_writer({"usage_log_enabled": True, "usage_log_path": str(tmp_path / "u.jsonl")})
    usage_adapter: SinkAdapterProtocol = UsageLogSinkAdapter(usage_writer)
    cli_adapter: SinkAdapterProtocol = CliUsageSinkAdapter(CliUsageSink(str(tmp_path / "c.jsonl")))

    assert isinstance(usage_adapter, SinkAdapterProtocol)
    assert isinstance(cli_adapter, SinkAdapterProtocol)
    assert usage_adapter.sink_name is SinkName.USAGE_JSONL
    assert cli_adapter.sink_name is SinkName.CLI_USAGE_JSONL

    assert usage_adapter.write_batch([_usage_event(1)]) == 1
    assert cli_adapter.write_batch([_cli_event(2)]) == 1
    assert usage_adapter.recover_tail_keys(100) == frozenset({"ev-001"})
    assert cli_adapter.recover_tail_keys(100) == frozenset({"cli-002"})


def test_usage_log_adapter_restart_recovery_zero_duplicates(tmp_path: Path) -> None:
    target = tmp_path / "usage.jsonl"
    cfg: dict[str, Any] = {"usage_log_enabled": True, "usage_log_path": str(target)}
    adapter1 = UsageLogSinkAdapter(create_usage_log_writer(cfg))
    assert adapter1.write_batch([_usage_event(i) for i in range(120)]) == 120

    adapter2 = UsageLogSinkAdapter(create_usage_log_writer(cfg))
    recovered = adapter2.recover_tail_keys(limit=100)
    assert len(recovered) == 100
    assert "ev-000" not in recovered and "ev-019" not in recovered
    assert "ev-020" in recovered and "ev-119" in recovered

    replay: list[EventRecordLike] = [_usage_event(i) for i in range(115, 125)]
    pending = [ev for ev in replay if str(ev["event_id"]) not in recovered]
    assert adapter2.write_batch(pending) == 5

    records = _jsonl_records(target)
    ids = [r["event_id"] for r in records]
    assert len(records) == 125 and len(set(ids)) == 125


def test_cli_usage_adapter_restart_recovery_zero_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENABLED_ENV, "1")
    target = tmp_path / "cli-usage.jsonl"
    adapter1 = CliUsageSinkAdapter(CliUsageSink(str(target)))
    assert adapter1.write_batch([_cli_event(i) for i in range(120)]) == 120

    adapter2 = CliUsageSinkAdapter(CliUsageSink(str(target)))
    recovered = adapter2.recover_tail_keys(limit=100)
    assert len(recovered) == 100
    assert "cli-000" not in recovered and "cli-019" not in recovered
    assert "cli-020" in recovered and "cli-119" in recovered

    replay = [_cli_event(i) for i in range(115, 125)]
    pending = [ev for ev in replay if str(ev.get("event_id") or ev.get("request_id")) not in recovered]
    assert adapter2.write_batch(pending) == 5

    records = _jsonl_records(target)
    ids = [r["request_id"] for r in records]
    assert len(records) == 125 and len(set(ids)) == 125


def test_tail_scan_event_ids_edge_cases_and_symlink_protection(tmp_path: Path) -> None:
    missing = tmp_path / "missing.jsonl"
    assert tail_scan_event_ids(str(missing), limit=100) == frozenset()
    assert tail_scan_event_ids(str(missing), limit=0) == frozenset()

    log = tmp_path / "mixed.jsonl"
    log.write_text(
        "\n".join([
            json.dumps({"request_id": "legacy-1"}),
            "{corrupted-json",
            json.dumps({"event_id": "ev-2", "request_id": "req-2"}),
            "[1, 2, 3]",
        ]) + "\n",
        encoding="utf-8",
    )
    assert tail_scan_event_ids(str(log), limit=100) == frozenset({"legacy-1", "ev-2"})
    assert tail_scan_event_ids(str(log), limit=2) == frozenset({"ev-2"})

    link = tmp_path / "symlink.jsonl"
    link.symlink_to(log)
    assert tail_scan_event_ids(str(link), limit=100) == frozenset()


def test_usage_log_adapter_disabled_vs_write_error(tmp_path: Path) -> None:
    disabled_path = tmp_path / "off" / "usage.jsonl"
    off_adapter = UsageLogSinkAdapter(
        create_usage_log_writer({"usage_log_enabled": False, "usage_log_path": str(disabled_path)})
    )
    assert off_adapter.write_batch([_usage_event(1)]) == 0
    assert off_adapter.state is SinkState.DISABLED
    assert off_adapter.last_status == "disabled"
    assert off_adapter.status_snapshot()["errors"] == 0
    assert not disabled_path.parent.exists()

    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    err_adapter = UsageLogSinkAdapter(
        create_usage_log_writer({"usage_log_enabled": True, "usage_log_path": str(blocker / "sub" / "usage.jsonl")})
    )
    assert err_adapter.write_batch([_usage_event(2)]) == 0
    assert err_adapter.last_status == "error"
    assert err_adapter.last_status != "disabled"
    snap = err_adapter.status_snapshot()
    assert snap["errors"] == 1 and bool(snap["last_error"])


def test_cli_usage_adapter_disabled_vs_overflow_or_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENABLED_ENV, "0")
    off_path = tmp_path / "off" / "cli.jsonl"
    off_sink = CliUsageSink(str(off_path))
    off_adapter = CliUsageSinkAdapter(off_sink)
    assert off_sink.write_status(_cli_event(1)) == "disabled"
    assert off_adapter.write_batch_with_status([_cli_event(1)]) == (0, "disabled")
    assert off_adapter.state is SinkState.DISABLED and off_adapter.last_status == "disabled"
    assert off_adapter.status_snapshot()["errors"] == 0 and not off_path.parent.exists()

    monkeypatch.setenv(ENABLED_ENV, "1")
    ok_adapter = CliUsageSinkAdapter(CliUsageSink(str(tmp_path / "ok.jsonl")))
    assert ok_adapter.write_batch_with_status([_cli_event(2)]) == (1, "written")
    assert ok_adapter.state is SinkState.ACTIVE and ok_adapter.last_status == "written"

    oversized = {k: "é" * 250 for k in CLI_USAGE_ALLOWLIST if k != "ts"}
    assert len(json.dumps(oversized).encode("utf-8")) > MAX_SINK_LINE_BYTES
    assert ok_adapter.write_batch_with_status([oversized]) == (0, "overflow_or_error")
    assert ok_adapter.state is SinkState.DEGRADED_OVERFLOW
    assert ok_adapter.last_status == "overflow_or_error"
    assert ok_adapter.status_snapshot()["errors"] == 1

    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    err_adapter = CliUsageSinkAdapter(CliUsageSink(str(blocker / "sub" / "cli.jsonl")))
    assert err_adapter.write_batch_with_status([_cli_event(3)]) == (0, "overflow_or_error")
    assert err_adapter.last_status != "disabled"


def test_cli_usage_adapter_allowlist_and_secret_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENABLED_ENV, "1")
    target = tmp_path / "cli-allowlist.jsonl"
    adapter = CliUsageSinkAdapter(CliUsageSink(str(target)))
    dirty: dict[str, Any] = {
        "event_id": "ev-allow-1",
        "prompt": "top-secret prompt",
        "api_key": "sk-ZZZZZZZZZZZZZZZZ",
        "messages": [{"role": "user", "content": "secret"}],
        "headers": {"Authorization": "Bearer secret-hdr"},
        "extra_unknown_key": "drop-me",
        "model": {"nested": "drop-me"},
        "route": "cli\nBearer sk-ABCDEF1234567890XYZ",
        "prompt_tokens": 42,
        "completion_tokens": 8,
        "total_tokens": 50,
        "usage_present": True,
    }
    assert adapter.write_batch_with_status([dirty]) == (1, "written")
    raw = target.read_text(encoding="utf-8")
    for forbidden in ("top-secret prompt", "api_key", "sk-ZZZ", "sk-ABCDEF", "messages", "headers", "extra_unknown_key"):
        assert forbidden not in raw
    rec = _jsonl_records(target)[0]
    assert set(rec) <= set(CLI_USAGE_ALLOWLIST)
    assert "model" not in rec and "event_id" not in rec
    assert rec["request_id"] == "ev-allow-1" and "\n" not in rec["route"]
    assert adapter.recover_tail_keys(limit=100) == frozenset({"ev-allow-1"})


def _all_usage_records(base: Path) -> list[dict[str, object]]:
    files = sorted((p for p in base.parent.iterdir() if p.name == base.name or p.name.startswith(f"{base.name}.")),
                   key=lambda p: (0 if p.name == base.name else int(p.name.rsplit(".", 1)[1])))
    return [json.loads(line) for p in files for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

def test_usage_log_mid_batch_rotation_crash_replay_zero_duplicates(tmp_path: Path) -> None:
    target, spool_dir = tmp_path / "usage.jsonl", tmp_path / "spool"
    spool_dir.mkdir()
    cfg: dict[str, object] = {"usage_log_enabled": True, "usage_log_path": str(target), "usage_log_max_bytes": 1, "usage_log_backup_count": 2, "usage_log_rotate_daily": False}
    seg, ev0, ev1, ev2 = SegmentKey("seg-rot", "sha-rot", 1, 1, "spool.ndjson", 1), _usage_event(0), _usage_event(1), _usage_event(2)
    fanout1 = TelemetryFanoutCoordinator(str(spool_dir), None, UsageLogSinkAdapter(create_usage_log_writer(cfg)))
    assert fanout1.process_batch(SegmentBatch(seg, (ev0, ev1), 0, 200)) == 0
    assert [r["event_id"] for r in _jsonl_records(target)] == ["ev-001"]
    assert [r["event_id"] for r in _jsonl_records(tmp_path / "usage.jsonl.1")] == ["ev-000"]
    ack_path = spool_dir / f"spool_ack_{SinkName.USAGE_JSONL.value}.json"
    assert ack_path.exists()
    ack_path.unlink()
    adapter2 = UsageLogSinkAdapter(create_usage_log_writer(cfg))
    assert adapter2.recover_tail_keys(limit=100) == frozenset({"ev-000", "ev-001"})
    assert TelemetryFanoutCoordinator(str(spool_dir), None, adapter2).process_batch(SegmentBatch(seg, (ev0, ev1, ev2), 0, 300)) == 0
    ids = [str(r["event_id"]) for r in _all_usage_records(target)]
    assert len(ids) == 3 and set(ids) == {"ev-000", "ev-001", "ev-002"}
    assert adapter2.recover_tail_keys(limit=2) == frozenset({"ev-001", "ev-002"})
    assert adapter2.recover_tail_keys(limit=3) == frozenset({"ev-000", "ev-001", "ev-002"})

def test_usage_log_large_lines_exceeding_legacy_byte_cap_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw_log = tmp_path / "raw-10kb.jsonl"
    _ = raw_log.write_text("\n".join(json.dumps({"event_id": f"big-{i:03d}", "pad": "x" * 10_000}) for i in range(105)) + "\n", encoding="utf-8")
    assert raw_log.stat().st_size > 1_000_000
    assert tail_scan_event_ids(str(raw_log), limit=100) == frozenset(f"big-{i:03d}" for i in range(5, 105))
    monkeypatch.setenv("BRIDGE_TELEMETRY_MAX_FIELD_LEN", "10500")
    target = tmp_path / "usage-10kb.jsonl"
    cfg: dict[str, object] = {"usage_log_enabled": True, "usage_log_path": str(target), "usage_log_max_bytes": 2_000_000}
    assert UsageLogSinkAdapter(create_usage_log_writer(cfg)).write_batch([_usage_event(i, account_id="a" * 10_000) for i in range(100)]) == 100
    assert all(len(line.encode("utf-8")) >= 10_000 for line in target.read_text(encoding="utf-8").splitlines())
    adapter2 = UsageLogSinkAdapter(create_usage_log_writer(cfg))
    recovered = adapter2.recover_tail_keys(limit=100)
    assert recovered == frozenset(f"ev-{i:03d}" for i in range(100))
    replay: list[EventRecordLike] = [_usage_event(i, account_id="a" * 10_000) for i in range(50, 110)]
    assert adapter2.write_batch([ev for ev in replay if str(ev["event_id"]) not in recovered]) == 10
    assert len(records := _jsonl_records(target)) == 110 and len({r["event_id"] for r in records}) == 110

def test_tail_scan_event_ids_nonblocking_fifo_and_file_checks(tmp_path: Path) -> None:
    reg, subdir, link, hardlink = tmp_path / "reg.jsonl", tmp_path / "dir.jsonl", tmp_path / "sym.jsonl", tmp_path / "hard.jsonl"
    _ = reg.write_text(json.dumps({"event_id": "ev-reg"}) + "\n", encoding="utf-8")
    assert tail_scan_event_ids(str(reg), limit=10) == frozenset({"ev-reg"})
    subdir.mkdir()
    link.symlink_to(reg)
    os.link(reg, hardlink)
    for bad in (subdir, link, hardlink):
        assert tail_scan_event_ids(str(bad), limit=10) == frozenset()
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO not supported on this platform")
    fifo = tmp_path / "pipe.jsonl"
    os.mkfifo(str(fifo))
    started = time.monotonic()
    assert tail_scan_event_ids(str(fifo), limit=100) == frozenset()
    assert time.monotonic() - started < 1.0
    assert create_usage_log_writer({"usage_log_enabled": True, "usage_log_path": str(fifo)}).recover_tail_keys(100) == frozenset()

def test_cli_usage_adapter_mid_batch_disabled_accounting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENABLED_ENV, "1")
    target = tmp_path / "cli-mid-disable.jsonl"
    sink = CliUsageSink(str(target))
    adapter, orig_write_status = CliUsageSinkAdapter(sink), sink.write_status
    def _write_then_disable(record: Mapping[str, object]) -> str:
        status = orig_write_status(record)
        monkeypatch.setenv(ENABLED_ENV, "0")
        return status
    monkeypatch.setattr(sink, "write_status", _write_then_disable)
    assert adapter.write_batch_with_status([_cli_event(1), _cli_event(2)]) == (1, "disabled")
    assert len(_jsonl_records(target)) == 1 and adapter.status_snapshot()["written"] == 1
    assert adapter.last_status == "disabled" and adapter.state is SinkState.DISABLED
    monkeypatch.setattr(sink, "write_status", orig_write_status)
    monkeypatch.setenv(ENABLED_ENV, "1")
    assert adapter.write_batch_with_status([_cli_event(3)]) == (1, "written")
    assert len(_jsonl_records(target)) == 2 and adapter.status_snapshot()["written"] == 2
