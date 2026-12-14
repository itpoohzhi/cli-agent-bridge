"""Cross-source request_id dedup tests for telemetry ingestion."""

from __future__ import annotations

from pathlib import Path

from core.telemetry_backend import insert_rows_atomic, open_telemetry_backend
from core.telemetry_config import TelemetryRuntimeConfig
from core.telemetry_contracts import TelemetryBackendKind
from core.telemetry_sql import make_row


def _backend(tmp_path: Path):
    cfg = TelemetryRuntimeConfig(db_backend=TelemetryBackendKind.SQLITE)
    return open_telemetry_backend(str(tmp_path / "t.sqlite3"), config=cfg)


def _row(rid: str, source: str | None, model: str):
    return make_row({"request_id": rid, "ts_epoch": 1704067200.0, "model": model,
                     "bridge_source": source, "status_code": 200})


def test_child_after_ingress_is_dropped(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    try:
        insert_rows_atomic(backend, [_row("r1", None, "gemini-4-neon")])
        insert_rows_atomic(backend, [_row("r1", "agy-bridge", "")])
        rows = backend._con.execute(
            "SELECT model, bridge_source FROM bridge_requests WHERE request_id = 'r1'"
        ).fetchall()
        assert rows == [("gemini-4-neon", None)]
    finally:
        backend.close()


def test_ingress_replaces_earlier_child(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    try:
        insert_rows_atomic(backend, [_row("r2", "agy-bridge", "")])
        insert_rows_atomic(backend, [_row("r2", None, "gemini-4-hydrogen")])
        rows = backend._con.execute(
            "SELECT model, bridge_source FROM bridge_requests WHERE request_id = 'r2'"
        ).fetchall()
        assert rows == [("gemini-4-hydrogen", None)]
    finally:
        backend.close()


def test_direct_child_without_ingress_is_kept(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    try:
        insert_rows_atomic(backend, [_row("r3", "agy-bridge", "gemini-4-neon")])
        rows = backend._con.execute(
            "SELECT model, bridge_source FROM bridge_requests WHERE request_id = 'r3'"
        ).fetchall()
        assert rows == [("gemini-4-neon", "agy-bridge")]
    finally:
        backend.close()
