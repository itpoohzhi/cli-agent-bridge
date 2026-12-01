"""Safe snapshot-copy JSONL-to-DuckDB telemetry reconciliation without locking live writer."""

from __future__ import annotations

import shutil
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from core.usage_report_render import load_jsonl, load_jsonl_sources

_SUMMARY_FIELDS = ("total_requests", "ok_requests", "prompt_tokens", "cached_tokens", "usage_present_requests")


def _stat_sig(path: Path) -> tuple[bool, int, int, float]:
    try:
        st = path.stat()
        return True, st.st_mtime_ns, st.st_size, st.st_mtime
    except FileNotFoundError:
        return False, 0, 0, 0.0


def _copy_db_snapshot(db_path: Path, snap_dir: Path) -> tuple[Path, float]:
    wal_path = Path(f"{db_path}.wal")
    pre_db, pre_wal = _stat_sig(db_path), _stat_sig(wal_path)
    snap_db = snap_dir / db_path.name
    shutil.copy2(db_path, snap_db)
    for suffix in (".wal", ".shm", "-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.is_file():
            shutil.copy2(sidecar, snap_dir / sidecar.name)
    post_db, post_wal = _stat_sig(db_path), _stat_sig(wal_path)
    if pre_db[:3] != post_db[:3] or pre_wal[:3] != post_wal[:3]:
        raise RuntimeError("snapshot_raced_during_copy")
    snap_cutoff = max(post_db[3], post_wal[3])
    return snap_db, snap_cutoff


def _query_duckdb_snapshot(
    snap_db: Path, *, min_ts_epoch: float | None = None, max_ts_epoch: float | None = None
) -> dict[str, Any]:
    import duckdb

    conn = duckdb.connect(str(snap_db), read_only=True)
    try:
        total_check = conn.execute("SELECT COUNT(*) FROM bridge_requests").fetchone()
        if total_check is None:
            raise RuntimeError("empty_count_result")
        clauses: list[str] = []
        params: list[float] = []
        if min_ts_epoch is not None:
            clauses.append("ts_epoch >= ?")
            params.append(min_ts_epoch)
        if max_ts_epoch is not None:
            clauses.append("ts_epoch <= ?")
            params.append(max_ts_epoch)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_requests,
                COALESCE(SUM(CASE WHEN status_code >= 200 AND status_code < 400 THEN 1 ELSE 0 END), 0) AS ok_requests,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                COALESCE(SUM(CASE WHEN usage_present THEN 1 ELSE 0 END), 0) AS usage_present_requests
            FROM bridge_requests {where}
            """,
            params,
        ).fetchone()
        assert row is not None
        ids = {
            str(r[0])
            for r in conn.execute(f"SELECT request_id FROM bridge_requests {where}", params).fetchall()
            if r[0]
        }
        return {
            "total_requests": int(row[0] or 0),
            "ok_requests": int(row[1] or 0),
            "prompt_tokens": int(row[2] or 0),
            "cached_tokens": int(row[3] or 0),
            "usage_present_requests": int(row[4] or 0),
            "request_ids": ids,
        }
    finally:
        conn.close()


def _aggregate_jsonl(records: Sequence[dict[str, Any]], *, max_ts_epoch: float | None = None) -> dict[str, Any]:
    filtered = [
        r
        for r in records
        if max_ts_epoch is None or float(r.get("ts_epoch") or 0.0) <= max_ts_epoch
    ]
    total = len(filtered)
    ok = sum(1 for r in filtered if 200 <= int(r.get("status_code") or r.get("http_status") or 0) < 400)
    prompt = sum(int(r.get("prompt_tokens") or 0) for r in filtered)
    cached = sum(int(r.get("cached_tokens") or 0) for r in filtered)
    usage_present = sum(1 for r in filtered if bool(r.get("usage_present")))
    ids = {str(r["request_id"]) for r in filtered if r.get("request_id")}
    return {
        "total_requests": total,
        "ok_requests": ok,
        "prompt_tokens": prompt,
        "cached_tokens": cached,
        "usage_present_requests": usage_present,
        "request_ids": ids,
    }


def reconcile_telemetry(
    jsonl_path: Path,
    db_path: Path,
    *,
    cli_jsonl_path: Path | None = None,
    include_cli: bool = False,
    days: float = 0.0,
    max_attempts: int = 3,
    retry_delay_s: float = 0.1,
    cutoff_at_snapshot: bool = True,
) -> dict[str, Any]:
    """Reconcile bridge `usage.jsonl` against a snapshot copy of DuckDB (and optionally summarize CLI logs).

    Returns dict with `status` in {'match', 'drift', 'indeterminate'} and exit_code {0, 1, 2}.
    """
    if not db_path.is_file():
        return {"status": "indeterminate", "exit_code": 2, "error": f"missing_db:{db_path}"}

    db_agg: dict[str, Any] | None = None
    last_err = ""
    min_ts = time.time() - days * 86400.0 if days > 0.0 else None
    snap_cutoff = time.time() if cutoff_at_snapshot else None
    for attempt in range(max(1, max_attempts)):
        try:
            with tempfile.TemporaryDirectory(prefix="telemetry-snap-") as tmp_dir:
                snap_db, consistent_cutoff = _copy_db_snapshot(db_path, Path(tmp_dir))
                if cutoff_at_snapshot:
                    snap_cutoff = consistent_cutoff
                db_agg = _query_duckdb_snapshot(snap_db, min_ts_epoch=min_ts, max_ts_epoch=snap_cutoff)
            break
        except Exception as exc:  # noqa: BLE001 — torn WAL / locked copy retries, else indeterminate
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < max(1, max_attempts):
                time.sleep(retry_delay_s)

    if db_agg is None:
        return {"status": "indeterminate", "exit_code": 2, "error": last_err}

    records, skipped = load_jsonl(str(jsonl_path), 0.0)
    if min_ts is not None:
        records = [r for r in records if float(r.get("ts_epoch") or 0.0) >= min_ts]
    sources = [str(jsonl_path)]
    cli_summary: dict[str, Any] | None = None
    if include_cli or cli_jsonl_path is not None:
        cli_recs, _, cli_srcs = load_jsonl_sources(
            str(cli_jsonl_path or jsonl_path.with_name("cli-usage.jsonl")),
            None,
            True,
            days,
        )
        cli_agg = _aggregate_jsonl(cli_recs, max_ts_epoch=snap_cutoff)
        cli_summary = {k: cli_agg[k] for k in _SUMMARY_FIELDS}
        sources.extend(cli_srcs)
    jsonl_agg = _aggregate_jsonl(records, max_ts_epoch=snap_cutoff)
    deltas = {
        field: jsonl_agg[field] - db_agg[field]
        for field in _SUMMARY_FIELDS
        if jsonl_agg[field] != db_agg[field]
    }
    missing_in_db = sorted(jsonl_agg["request_ids"] - db_agg["request_ids"])
    missing_in_jsonl = sorted(db_agg["request_ids"] - jsonl_agg["request_ids"])
    has_drift = bool(deltas or missing_in_db or missing_in_jsonl)
    out: dict[str, Any] = {
        "status": "drift" if has_drift else "match",
        "exit_code": 1 if has_drift else 0,
        "skipped_lines": skipped,
        "sources": sources,
        "cutoff_ts_epoch": snap_cutoff,
        "jsonl": {k: jsonl_agg[k] for k in _SUMMARY_FIELDS},
        "duckdb": {k: db_agg[k] for k in _SUMMARY_FIELDS},
        "deltas": deltas,
        "missing_in_db_count": len(missing_in_db),
        "missing_in_jsonl_count": len(missing_in_jsonl),
        "missing_in_db_sample": missing_in_db[:10],
        "missing_in_jsonl_sample": missing_in_jsonl[:10],
    }
    if cli_summary is not None:
        out["cli_usage"] = cli_summary
    return out
