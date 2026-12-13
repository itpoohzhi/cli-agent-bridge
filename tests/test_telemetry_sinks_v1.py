"""Контрактные тесты telemetry sink-адаптеров: протокол, tail-scan recovery, статусы и allowlist."""

from __future__ import annotations

import json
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
from core.telemetry_contracts import EventRecordLike, SinkAdapterProtocol, SinkName, SinkState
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
