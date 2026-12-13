"""W09: lock-free runtime-срез, совместимый payload и отсутствие утечек секретов."""

import json
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from types import SimpleNamespace
import pytest
from core import runtime_env
from core.request_telemetry import RequestTelemetryStore
from core.telemetry_contracts import MetricsSnapshot
from core.telemetry_hooks import TelemetryHooksMixin
from core.telemetry_lifecycle import UsageSinkAdapter, bridges_flag_enabled
from core.telemetry_query import TelemetryReader

LEGACY_KEYS = {
    "enabled", "disabled", "engine", "split_store", "db_path", "window_hours", "generated_at",
    "dropped_events", "prune_errors", "usage_log_errors", "queue_size", "spool_status", "summary",
    "by_model", "by_backend", "by_client", "by_hour", "by_day", "by_role", "recent_requests",
    "prompt_anomalies", "anomalies_candidates_truncated", "usage_log", "architecture_flow",
}


class _Reader(TelemetryReader):
    def ensure_open(self) -> bool:
        return False


class _SnapshotProvider:
    def __init__(self, snapshot: MetricsSnapshot) -> None:
        self._snapshot = snapshot

    def get_snapshot(self) -> MetricsSnapshot:
        return self._snapshot


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def is_enabled(self) -> bool:
        return True

    def record_request(self, event: dict[str, Any]) -> None:
        self.events.append(event)


class _Hooks(TelemetryHooksMixin):
    def __init__(self, canary: str) -> None:
        self.headers = {"Authorization": f"Bearer {canary}", "User-Agent": "w09-test/1"}
        self.command, self.path, self.client_address = "POST", "/v1/chat/completions", ("127.0.0.1", 1234)
        self.set_telemetry_sink(_Sink())


def test_snapshot_read_is_lock_free() -> None:
    store = _Reader(":memory:", {})
    snapshot = MetricsSnapshot(spool_lag_bytes=123, rows_per_flush=7)
    store.set_snapshot_provider(_SnapshotProvider(snapshot))
    result: list[dict[str, Any]] = []
    with store._db_lock:
        thread = threading.Thread(target=lambda: result.append(store.get_telemetry_payload()))
        thread.start()
        thread.join(timeout=1.0)
        assert not thread.is_alive(), "runtime snapshot blocked on _db_lock"
        assert result[0]["spool_lag_bytes"] == 123
        assert result[0]["rows_per_flush"] == 7


def test_payload_contract_has_new_and_legacy_keys() -> None:
    snapshot = MetricsSnapshot(
        spool_lag_bytes=321, rows_per_flush=9, db_backend_configured="duckdb",
        db_backend_effective="sqlite3", db_fallback_used=True, db_fallback_reason="missing_extension",
        sink_states={"stdout": "ok"}, sink_overflow_counts={"stdout": 2},
    )
    store = _Reader(":memory:", {})
    store.set_snapshot_provider(_SnapshotProvider(snapshot))
    payload = store.get_telemetry_payload()
    assert LEGACY_KEYS <= payload.keys()
    expected = {
        "spool_lag_bytes": 321, "rows_per_flush": 9, "db_backend_configured": "duckdb",
        "db_backend_effective": "sqlite3", "db_fallback_used": True,
        "db_fallback_reason": "missing_extension", "sink_states": {"stdout": "ok"},
        "sink_overflow_counts": {"stdout": 2},
    }
    assert {key: payload[key] for key in expected} == expected
    assert payload["quality_audit"] == asdict(snapshot.quality)
    assert payload["session_index"] == asdict(snapshot.session_index)
    assert payload["spool_status"]["spool_lag_bytes"] == 321


def test_502_error_type_and_canary_secrets_do_not_leak() -> None:
    canary = "sk-canary-w09-secret"
    hooks = _Hooks(canary)
    hooks._telemetry_begin()
    error = {"error": {"type": "bad_gateway", "message": canary}}
    body = json.dumps(error).encode()
    hooks._telemetry_error_response(502, error, body)
    events = hooks._telemetry_sink.events
    assert len(events) == 1
    event = events[0]
    assert (event["status_code"], event["error_type"], event["auth_mode"]) == (502, "bad_gateway", "bearer")
    assert canary not in json.dumps(event)


def test_hooks_module_line_budget() -> None:
    assert len(Path("core/telemetry_hooks.py").read_text().splitlines()) <= 285
    assert len(Path("core/telemetry_lifecycle.py").read_text().splitlines()) <= 150


def test_runtime_snapshot_redacts_failed_backend_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    canary = "sk-ant-secret-backend-canary-999"
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_DB_BACKEND", "duckdb")
    monkeypatch.setattr("core.request_telemetry.duckdb", SimpleNamespace(connect=lambda *_a: (_ for _ in ()).throw(RuntimeError(f"Authorization: Bearer {canary}"))))
    store = RequestTelemetryStore(str(tmp_path / "fail" / "t.duckdb"), autostart=False)
    try:
        assert store.ensure_open() is False
        snap = store.runtime_snapshot()
        payload = store.get_telemetry_payload()
        assert snap.db_backend_effective == "disabled" and payload["db_backend_effective"] == "disabled"
        assert snap.db_fallback_reason and canary not in snap.db_fallback_reason
        assert canary not in json.dumps(payload)
    finally:
        store.close()


def test_bridges_dynamic_config_and_usage_sink_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "dynamic.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv("BRIDGE_TELEMETRY_BRIDGES", raising=False)
    runtime_env._SNAPSHOTS.clear()
    assert bridges_flag_enabled() is True
    cfg.write_text(json.dumps({"BRIDGE_TELEMETRY_BRIDGES": False}), encoding="utf-8")
    runtime_env._SNAPSHOTS.clear()
    assert bridges_flag_enabled() is False
    cfg.write_text(json.dumps({"BRIDGE_TELEMETRY_BRIDGES": True}), encoding="utf-8")
    runtime_env._SNAPSHOTS.clear()
    assert bridges_flag_enabled() is True
    bumps: list[str] = []
    host = SimpleNamespace(_usage_log=None, _rows=lambda evs: [(e.get("request_id"),) for e in evs], _bump=lambda k, n=1: bumps.append(k))
    sink = UsageSinkAdapter(host)
    assert sink.write_batch([{"request_id": "r1"}]) == 0 and sink.recover_tail_keys(5) == frozenset()
    host._usage_log = SimpleNamespace(write_rows=lambda *_a: (_ for _ in ()).throw(OSError("boom")), recover_tail_keys=lambda _n: frozenset({"r1"}))
    with pytest.raises(OSError, match="boom"):
        sink.write_batch([{"request_id": "r1"}])
    assert bumps == ["usage_log_errors"] and sink.recover_tail_keys(5) == frozenset({"r1"})
