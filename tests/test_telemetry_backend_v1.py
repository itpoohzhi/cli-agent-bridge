"""W04: unit-тесты telemetry_sql (coerce ts_epoch, DDL) и telemetry_backend (DuckDB/SQLite, дедуп, prune)."""

from __future__ import annotations

import ast
import logging
import math
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.telemetry_backend as tb
from core.telemetry_backend import (
    BackendStatus, BackendUnavailableError, BatchInsertItem, BatchInsertResult, TelemetryDbBackend,
    open_telemetry_backend, prune_bridge_requests,
)
from core.telemetry_config import ENV_DB_BACKEND, TelemetryRuntimeConfig
from core.telemetry_contracts import EventIdentity, TelemetryBackendKind
from core.telemetry_quality import MAX_VALID_TS_EPOCH, build_event_identity
from core.telemetry_sql import INGESTED_HASHES_SCHEMA, INSERT_SQL, NAMES, make_row

_ROOT = Path(__file__).resolve().parents[1]
_TS_IDX = NAMES.index("ts_epoch")
_ISO_IDX = NAMES.index("ts_iso")


def _make_item(source_id: str, event_id: str, payload: str, seg: str = "seg-1") -> BatchInsertItem:
    identity: EventIdentity = build_event_identity(source_id, event_id, (("payload", payload),))
    row = make_row({"request_id": event_id, "ts_epoch": 1_704_067_200.0, "model": payload, "status_code": 200})
    return BatchInsertItem(identity=identity, row=row, segment_uid=seg)


def _open_for_kind(tmp_path: Path, kind: TelemetryBackendKind, max_rows: int = 100) -> TelemetryDbBackend:
    if kind is TelemetryBackendKind.DUCKDB:
        pytest.importorskip("duckdb")
    cfg = TelemetryRuntimeConfig(db_backend=kind, hash_retention_max_rows=max_rows)
    return open_telemetry_backend(str(tmp_path / kind.value / "telemetry.duckdb"), config=cfg)


def test_w04_module_limits_and_schema_invariants() -> None:
    """Инварианты W04: бюджет LOC, <=40 LOC/fn, <=5 params, 0 dict DTO, 45 колонок и DDL хэшей."""
    budgets = (("core/telemetry_sql.py", 255), ("core/telemetry_backend.py", 262), ("tests/test_telemetry_backend_v1.py", 240))
    for rel, limit in budgets:
        src = (_ROOT / rel).read_text(encoding="utf-8")
        assert len(src.splitlines()) <= limit, (rel, len(src.splitlines()))
        for node in ast.walk(ast.parse(src, filename=rel)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                params = len(args.posonlyargs) + len(args.args) + len(args.kwonlyargs) + bool(args.vararg) + bool(args.kwarg)
                assert (node.end_lineno or 0) - node.lineno + 1 <= 40, (rel, node.name)
                assert params <= 5, (rel, node.name)
            if rel == "core/telemetry_backend.py" and isinstance(node, ast.AnnAssign):
                assert not any(isinstance(p, ast.Name) and p.id == "dict" for p in ast.walk(node.annotation))
    assert len(NAMES) == 45
    assert "telemetry_ingested_hashes" in INGESTED_HASHES_SCHEMA
    assert "PRIMARY KEY (source_id, event_id)" in INGESTED_HASHES_SCHEMA


@pytest.mark.parametrize("bad_ts", [-10.0, 0.0, math.nan, math.inf, -math.inf, 1e20, MAX_VALID_TS_EPOCH + 1.0, True])
def test_make_row_coerces_broken_ts_epoch_safely(bad_ts: object) -> None:
    """Битые ts_epoch безопасно коэрсятся из ts_iso или текущего времени без OverflowError."""
    from_iso = make_row({"request_id": "r-iso", "ts_epoch": bad_ts, "ts_iso": "2024-06-15T10:20:30Z"})
    assert from_iso[_TS_IDX] == 1_718_446_830.0
    assert from_iso[_ISO_IDX] == "2024-06-15T10:20:30Z"

    fallback = make_row({"request_id": "r-now", "ts_epoch": bad_ts})
    ts_val = fallback[_TS_IDX]
    assert isinstance(ts_val, float) and math.isfinite(ts_val) and 0.0 < ts_val <= MAX_VALID_TS_EPOCH
    assert isinstance(fallback[_ISO_IDX], str) and fallback[_ISO_IDX].endswith("Z")


def test_backend_explicit_sqlite_ignores_duckdb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """REQ-02: BRIDGE_TELEMETRY_DB_BACKEND=sqlite выбирает sqlite напрямую без обращения к duckdb."""
    monkeypatch.setenv(ENV_DB_BACKEND, "sqlite")
    monkeypatch.setattr(tb, "duckdb", SimpleNamespace(connect=lambda *_a: (_ for _ in ()).throw(AssertionError("no duckdb"))))
    with open_telemetry_backend(str(tmp_path / "sq" / "t.duckdb")) as sq:
        assert sq.status == BackendStatus(TelemetryBackendKind.SQLITE, TelemetryBackendKind.SQLITE, False, "", sq.status.db_path)
        assert sq.status.db_path.endswith(".sqlite3")
        assert sq.insert_batch_atomic([]) == BatchInsertResult()
    sq.close()
    with pytest.raises(BackendUnavailableError, match="closed"):
        sq.count_rows()


def test_backend_selection_duckdb_and_auto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """REQ-02: при доступном duckdb режимы duckdb и auto открывают DuckDB без fallback."""
    pytest.importorskip("duckdb")
    for env_val, expected_cfg in (("duckdb", TelemetryBackendKind.DUCKDB), ("auto", TelemetryBackendKind.AUTO)):
        monkeypatch.setenv(ENV_DB_BACKEND, env_val)
        with open_telemetry_backend(str(tmp_path / env_val / "t.duckdb")) as bk:
            assert bk.status == BackendStatus(expected_cfg, TelemetryBackendKind.DUCKDB, False, "", bk.status.db_path)


def test_auto_fallback_redacts_secret_canary_in_status_and_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """REQ-02: в auto при отказе/отсутствии duckdb fallback на sqlite пишет redacted причину и warning."""
    canaries = ("CANARY_BEARER_999", "sk-canarysecret1234", "CANARY_PWD_777")
    boom = f"locked Authorization: Bearer {canaries[0]} key={canaries[1]} http://u:{canaries[2]}@127.0.0.1:9"
    monkeypatch.setenv(ENV_DB_BACKEND, "auto")
    monkeypatch.setattr(tb, "duckdb", SimpleNamespace(connect=lambda *_a: (_ for _ in ()).throw(OSError(boom))))
    with caplog.at_level(logging.WARNING, logger=tb.__name__):
        with open_telemetry_backend(str(tmp_path / "fb" / "t.duckdb")) as bk:
            st = bk.status
            assert st.configured is TelemetryBackendKind.AUTO and st.effective is TelemetryBackendKind.SQLITE
            assert st.fallback_used is True and "[REDACTED]" in st.fallback_reason and st.db_path.endswith(".sqlite3")
            for secret in canaries:
                assert secret not in st.fallback_reason and secret not in caplog.text
    assert any(rec.levelno == logging.WARNING and "[REDACTED]" in rec.getMessage() for rec in caplog.records)

    monkeypatch.setattr(tb, "duckdb", None)
    with open_telemetry_backend(str(tmp_path / "none" / "t.duckdb")) as bk_none:
        assert bk_none.status.fallback_used is True and bk_none.status.effective is TelemetryBackendKind.SQLITE
        assert "duckdb" in bk_none.status.fallback_reason.lower()


def test_explicit_duckdb_forbids_silent_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """REQ-02: BRIDGE_TELEMETRY_DB_BACKEND=duckdb никогда не откатывается на sqlite и редактирует ошибку."""
    monkeypatch.setenv(ENV_DB_BACKEND, "duckdb")
    target = tmp_path / "strict" / "t.duckdb"
    monkeypatch.setattr(tb, "duckdb", None)
    with pytest.raises(BackendUnavailableError, match="duckdb"):
        open_telemetry_backend(str(target))
    assert not target.with_suffix(".sqlite3").exists()

    secret_err = "open fail Authorization: Bearer STRICT_CANARY_42"
    monkeypatch.setattr(tb, "duckdb", SimpleNamespace(connect=lambda *_a: (_ for _ in ()).throw(RuntimeError(secret_err))))
    with pytest.raises(BackendUnavailableError) as exc_info:
        open_telemetry_backend(str(target))
    assert "[REDACTED]" in str(exc_info.value) and "STRICT_CANARY_42" not in str(exc_info.value)
    assert not target.with_suffix(".sqlite3").exists()


@pytest.mark.parametrize("kind", [TelemetryBackendKind.SQLITE, TelemetryBackendKind.DUCKDB])
def test_atomic_insert_dedup_conflict_and_rollback(
    tmp_path: Path, kind: TelemetryBackendKind, caplog: pytest.LogCaptureFixture
) -> None:
    """CLM-04: 0 дублей при реплее, фиксация конфликта payload_hash без дубля и атомарный rollback."""
    it1, it2 = _make_item("src-a", "ev-1", "model-a"), _make_item("src-a", "ev-2", "model-b")
    it1_conflict, it3 = _make_item("src-a", "ev-1", "model-tampered"), _make_item("src-a", "ev-3", "model-c")
    with _open_for_kind(tmp_path, kind) as bk:
        first = bk.insert_batch_atomic([it1, it2, it1], ingested_ts=1_700_000_000.0)
        assert (first.inserted, first.duplicates, first.conflicts) == (2, 1, 0) and bk.count_rows() == (2, 2)

        replay = bk.insert_batch_atomic([it1, it2], ingested_ts=1_700_000_010.0)
        assert (replay.inserted, replay.duplicates, replay.conflicts) == (0, 2, 0) and bk.count_rows() == (2, 2)

        with caplog.at_level(logging.WARNING, logger=tb.__name__):
            mixed = bk.insert_batch_atomic([it1_conflict, it3], ingested_ts=1_700_000_020.0)
        assert (mixed.inserted, mixed.duplicates, mixed.conflicts) == (1, 0, 1)
        assert mixed.conflict_keys == (("src-a", "ev-1"),) and bk.count_rows() == (3, 3)

        bad = BatchInsertItem(identity=build_event_identity("src-a", "ev-bad", (("x", "1"),)), row=("short",))
        with pytest.raises(Exception):
            bk.insert_batch_atomic([_make_item("src-a", "ev-4", "model-d"), bad], ingested_ts=1_700_000_030.0)
        assert bk.count_rows() == (3, 3)


@pytest.mark.parametrize("kind", [TelemetryBackendKind.SQLITE, TelemetryBackendKind.DUCKDB])
def test_prune_ingested_hashes_protects_min_unacked_and_caps_idle(tmp_path: Path, kind: TelemetryBackendKind) -> None:
    """G-2-01: prune никогда не удаляет записи >= min_unacked_created_epoch; cap работает без активных сегментов."""
    with _open_for_kind(tmp_path, kind, max_rows=2) as bk:
        for idx, ts in enumerate((100.0, 200.0, 300.0, 400.0, 500.0, 600.0), start=1):
            bk.insert_batch_atomic([_make_item("src-p", f"ev-{idx}", f"m-{idx}")], ingested_ts=ts)
        assert bk.count_rows() == (6, 6)

        res_nan = bk.prune_ingested_hashes(ttl_cutoff_epoch=999.0, min_unacked_created_epoch=math.nan, max_rows=1)
        assert (res_nan.deleted_ttl, res_nan.deleted_overflow, res_nan.remaining) == (0, 0, 6)

        res_active = bk.prune_ingested_hashes(ttl_cutoff_epoch=550.0, min_unacked_created_epoch=250.0, max_rows=2)
        assert (res_active.deleted_ttl, res_active.deleted_overflow, res_active.remaining) == (2, 0, 4)

        res_boundary = bk.prune_ingested_hashes(ttl_cutoff_epoch=450.0, min_unacked_created_epoch=300.0, max_rows=1)
        assert (res_boundary.deleted_ttl, res_boundary.deleted_overflow, res_boundary.remaining) == (0, 0, 4)

        res_idle = bk.prune_ingested_hashes(ttl_cutoff_epoch=200.0, min_unacked_created_epoch=None)
        assert (res_idle.deleted_ttl, res_idle.deleted_overflow, res_idle.remaining) == (0, 2, 2)
        kept = [r[0] for r in bk.connection.execute("SELECT event_id FROM telemetry_ingested_hashes ORDER BY ingested_ts").fetchall()]
        assert kept == ["ev-5", "ev-6"]


@pytest.mark.parametrize("kind", [TelemetryBackendKind.SQLITE, TelemetryBackendKind.DUCKDB])
def test_prune_bridge_requests_retains_exact_max_rows_on_equal_and_mixed_ts(tmp_path: Path, kind: TelemetryBackendKind) -> None:
    """RW-005: max_rows удаляет ровно избыток с детерминированным tie-breaking без сноса равных ts_epoch."""
    now = time.time()
    with _open_for_kind(tmp_path, kind) as bk:
        con = bk.connection
        con.executemany(INSERT_SQL, [make_row({"request_id": f"eq-{i}", "ts_epoch": now}) for i in range(3)])
        prune_bridge_requests(con, retention_days=1.0, max_rows=2)
        assert [r[0] for r in con.execute("SELECT request_id FROM bridge_requests ORDER BY rowid").fetchall()] == ["eq-1", "eq-2"]
        mixed = [("old", now - 200_000.0), ("eq-a", now), ("eq-b", now), ("new", now + 1.0)]
        con.executemany(INSERT_SQL, [make_row({"request_id": rid, "ts_epoch": ts}) for rid, ts in mixed])
        prune_bridge_requests(con, retention_days=1.0, max_rows=2)
        assert [r[0] for r in con.execute("SELECT request_id FROM bridge_requests ORDER BY rowid").fetchall()] == ["eq-b", "new"]
        prune_bridge_requests(con, retention_days=1.0, max_rows=0)
        assert bk.count_rows()[0] == 0


@pytest.mark.parametrize("kind", [TelemetryBackendKind.SQLITE, TelemetryBackendKind.DUCKDB])
def test_prune_ingested_hashes_caps_below_watermark_and_preserves_protected(tmp_path: Path, kind: TelemetryBackendKind) -> None:
    """RW-006: overflow prune под watermark удерживает cap (100001 -> 100000), не трогая записи >= watermark."""
    cte = (
        "WITH RECURSIVE seq(i) AS (SELECT 0 UNION ALL SELECT i + 1 FROM seq WHERE i < 100000) "
        "INSERT INTO telemetry_ingested_hashes SELECT 's', 'e-' || CAST(i AS VARCHAR), 'h', 100.0, 'u' FROM seq"
    )
    with _open_for_kind(tmp_path, kind, max_rows=100_000) as bk:
        bk.connection.execute(cte)
        res = bk.prune_ingested_hashes(ttl_cutoff_epoch=50.0, min_unacked_created_epoch=1000.0, max_rows=100_000)
        assert (res.deleted_ttl, res.deleted_overflow, res.remaining) == (0, 1, 100_000)
        bk.insert_batch_atomic([_make_item("p", "hi-1", "m1"), _make_item("p", "hi-2", "m2")], ingested_ts=1500.0)
        res2 = bk.prune_ingested_hashes(ttl_cutoff_epoch=50.0, min_unacked_created_epoch=1000.0, max_rows=100_000)
        assert (res2.deleted_overflow, res2.remaining) == (2, 100_000)
        res3 = bk.prune_ingested_hashes(ttl_cutoff_epoch=50.0, min_unacked_created_epoch=1000.0, max_rows=1)
        assert (res3.deleted_overflow, res3.remaining) == (99_998, 2)
        kept = [r[0] for r in bk.connection.execute("SELECT event_id FROM telemetry_ingested_hashes ORDER BY event_id").fetchall()]
        assert kept == ["hi-1", "hi-2"]
