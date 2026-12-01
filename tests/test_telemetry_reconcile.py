"""Tests for usage_present summary column, header rendering, and DuckDB snapshot reconcile."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.telemetry_reconcile import reconcile_telemetry
from core.telemetry_sql import SCHEMA, SUMMARY_COLS, select_aggregates
from core.usage_report_render import _format_head


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _seed_duckdb(db_path: Path, rows: list[dict[str, object]]) -> None:
    duckdb = pytest.importorskip("duckdb")
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(f"CREATE TABLE bridge_requests ({SCHEMA})")
        for r in rows:
            conn.execute(
                "INSERT INTO bridge_requests (request_id, ts_epoch, status_code, prompt_tokens, cached_tokens, usage_present) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    r["request_id"],
                    r["ts_epoch"],
                    r["status_code"],
                    r["prompt_tokens"],
                    r["cached_tokens"],
                    r["usage_present"],
                ],
            )
    finally:
        conn.close()


def test_summary_cols_and_render_include_usage_present() -> None:
    assert "usage_present_requests" in SUMMARY_COLS
    sql_expr = select_aggregates(SUMMARY_COLS)
    assert "AS usage_present_requests" in sql_expr

    head = _format_head(
        {
            "source": "/tmp/usage.jsonl",
            "summary": {
                "total_requests": 5,
                "ok_requests": 4,
                "error_requests": 1,
                "usage_present_requests": 3,
                "prompt_tokens": 1000,
                "completion_tokens": 100,
                "cached_tokens": 250,
                "cache_hit_pct": 25.0,
                "cache_creation_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 1100,
            },
        }
    )
    assert "usage_present=3/4" in head


def test_reconcile_match_drift_and_indeterminate(tmp_path: Path) -> None:
    jsonl = tmp_path / "usage.jsonl"
    db = tmp_path / "bridge_telemetry.duckdb"
    rows = [
        {"request_id": "r1", "ts_epoch": 1000.0, "status_code": 200, "prompt_tokens": 500, "cached_tokens": 200, "usage_present": True},
        {"request_id": "r2", "ts_epoch": 1010.0, "status_code": 502, "prompt_tokens": 0, "cached_tokens": 0, "usage_present": False},
    ]
    _write_jsonl(jsonl, rows)
    _seed_duckdb(db, rows)

    res_ok = reconcile_telemetry(jsonl, db, cutoff_at_snapshot=False)
    assert res_ok["status"] == "match" and res_ok["exit_code"] == 0
    assert res_ok["jsonl"]["usage_present_requests"] == 1

    # Inject drift into JSONL
    _write_jsonl(
        jsonl,
        [*rows, {"request_id": "r3", "ts_epoch": 1020.0, "status_code": 200, "prompt_tokens": 100, "cached_tokens": 50, "usage_present": True}],
    )
    res_drift = reconcile_telemetry(jsonl, db, cutoff_at_snapshot=False)
    assert res_drift["status"] == "drift" and res_drift["exit_code"] == 1
    assert res_drift["missing_in_db_count"] == 1

    # Corrupt DB yields indeterminate (exit 2), never false PASS
    bad_db = tmp_path / "corrupt.duckdb"
    bad_db.write_bytes(b"not-a-duckdb-file")
    res_ind = reconcile_telemetry(jsonl, bad_db, max_attempts=2, retry_delay_s=0.01)
    assert res_ind["status"] == "indeterminate" and res_ind["exit_code"] == 2

    # WAL vanishing or changing mid-copy fails closed to indeterminate, not false drift
    from core import telemetry_reconcile as tr

    orig_copy2 = tr.shutil.copy2

    def racing_copy2(src: Path, dst: Path) -> object:
        res = orig_copy2(src, dst)
        if Path(src).name == db.name:
            Path(f"{db}.wal").write_bytes(b"raced-wal")
        return res

    import unittest.mock as mock

    with mock.patch.object(tr.shutil, "copy2", side_effect=racing_copy2):
        res_race = reconcile_telemetry(jsonl, db, max_attempts=2, retry_delay_s=0.01)
    assert res_race["status"] == "indeterminate" and res_race["exit_code"] == 2
    assert "snapshot_raced_during_copy" in res_race["error"]
