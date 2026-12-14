"""Lock conflict DuckDB временно блокирует открытие: fallback на SQLite не выбирается, события буферизуются."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import core.request_telemetry as rt
from core.request_telemetry import RequestTelemetryStore


def _event(request_id: str) -> dict[str, object]:
    return {
        "request_id": request_id,
        "status_code": 200,
        "model": "m",
        "bridge_source": "hub",
    }


def test_lock_conflict_defers_open_and_flushes_buffered_event_to_duckdb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_duckdb = pytest.importorskip("duckdb")

    def fail_lock(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(
            'IOException: IO Error: Could not set lock on file "x.duckdb": '
            "Conflicting lock is held in python (PID 123) by user u"
        )

    monkeypatch.setattr(rt, "duckdb", SimpleNamespace(connect=fail_lock))
    db = tmp_path / "locked.duckdb"
    store = RequestTelemetryStore(str(db), autostart=False, enabled=True)
    try:
        assert store.record_request(_event("req-locked-1")) is True
        assert store._ready is False
        assert store.engine != "sqlite3"
        payload = store.get_telemetry_payload()
        assert payload["db_fallback_used"] is False
        assert payload["split_store"] is False
        assert "lock" in str(payload["db_fallback_reason"]).lower()
        assert not db.with_suffix(".sqlite3").exists()
        monkeypatch.setattr(rt, "duckdb", real_duckdb)
        assert store.ensure_open() is True
        assert store.engine == "duckdb"
        assert store._split_store is False
        assert store.flush() == 1
        assert (
            int(
                store._con.execute("SELECT COUNT(*) FROM bridge_requests").fetchone()[0]
            )
            == 1
        )
    finally:
        store.close()


def test_lock_conflict_in_explicit_duckdb_mode_is_also_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_duckdb = pytest.importorskip("duckdb")
    monkeypatch.setenv("BRIDGE_TELEMETRY_DB_BACKEND", "duckdb")

    def fail_lock(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(
            'IO Error: Could not set lock on file "x.duckdb": Conflicting lock is held in python (PID 1)'
        )

    monkeypatch.setattr(rt, "duckdb", SimpleNamespace(connect=fail_lock))
    store = RequestTelemetryStore(
        str(tmp_path / "explicit.duckdb"), autostart=False, enabled=True
    )
    try:
        assert store.ensure_open() is False
        assert store._ready is False
        assert store._opened is False
        monkeypatch.setattr(rt, "duckdb", real_duckdb)
        assert store.ensure_open() is True
        assert store.engine == "duckdb"
    finally:
        store.close()
