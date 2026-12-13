"""E2E-контракт Stage 3: store + fanout + session index + payload и fallback."""
from __future__ import annotations
import json
import time
from pathlib import Path
import pytest
from core.request_telemetry import RequestTelemetryStore

def _event(index: int) -> dict[str, str]:
    return {"request_id": f"e2e-{index}", "source_id": "bridge", "endpoint": "/v1/chat", "status": "200"}

def _store(tmp_path: Path, **kwargs) -> RequestTelemetryStore:
    kwargs.setdefault("autostart", False)
    return RequestTelemetryStore(str(tmp_path / "telemetry.duckdb"), force_sqlite=True, **kwargs)

def _count(store: RequestTelemetryStore) -> int:
    return int(store._con.execute("SELECT COUNT(*) FROM bridge_requests").fetchone()[0])

def test_e2e_store_session_index_and_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SESSION_INDEX_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SESSIONS_DIR", str(tmp_path / "sessions"))
    db = tmp_path / "session_index.sqlite3"
    monkeypatch.setenv("BRIDGE_TELEMETRY_SESSION_INDEX_DB", str(db))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "s.jsonl").write_text(json.dumps({"request_id": "req-pii", "message": "secret@example.com"}) + "\n")
    store = _store(tmp_path, autostart=True)
    try:
        assert store.record_request(_event(1))
        assert store.flush() == 1
        deadline = time.monotonic() + 1.0
        while not db.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert db.exists()
        text = db.read_bytes().decode("utf-8", errors="ignore")
        assert "secret@example.com" not in text
        payload = store.get_telemetry_payload()
        assert "spool_lag_bytes" in payload
        assert "rows_per_flush" in payload
        assert "db_backend_configured" in payload
        assert "db_backend_effective" in payload
        assert "session_index" in payload
        snapshot = store.runtime_snapshot()
        assert snapshot.spool_lag_bytes >= 0
        assert snapshot.rows_per_flush >= 1.0
        assert snapshot.db_backend_effective == "sqlite"
    finally:
        store.close()

def test_duckdb_to_sqlite_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr("core.request_telemetry.duckdb", None)
    store = RequestTelemetryStore(str(tmp_path / "fallback.duckdb"), autostart=False)
    try:
        assert store.ensure_open()
        payload = store.get_telemetry_payload()
        assert payload["db_fallback_used"] is True
        assert payload["db_fallback_reason"]
        assert payload["db_backend_effective"] == "sqlite"
    finally:
        store.close()

def test_on_off_quiesce_and_zero_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
    store = _store(tmp_path, autostart=True)
    try:
        assert store.record_request(_event(1))
        assert store.flush() == 1
        before = _count(store)
        monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "false")
        started = time.monotonic()
        assert store.ensure_open() is False
        assert time.monotonic() - started <= 1.0
        assert store.record_request(_event(2)) is False
        assert store.flush() == 0
        assert _count(store) == before
    finally:
        store.close()

def test_clm01_flush_100_events_under_half_second(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
    store = _store(tmp_path)
    try:
        for index in range(100):
            assert store.record_request(_event(index))
        started = time.monotonic()
        assert store.flush(100) == 100
        assert time.monotonic() - started < 0.5
    finally:
        store.close()

def test_request_telemetry_line_budget():
    assert len(Path("core/request_telemetry.py").read_text().splitlines()) <= 250

def test_duckdb_direct_sqlite_rows(tmp_path, monkeypatch):
    pytest.importorskip("duckdb")
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
    store = RequestTelemetryStore(str(tmp_path / "direct.duckdb"), autostart=False)
    try:
        assert store.ensure_open()
        assert store.record_request(_event(1))
        assert store.flush() == 1
    finally:
        store.close()
