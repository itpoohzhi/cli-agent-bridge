"""Контракт схемы DuckDB/sqlite3: named INSERT_SQL, legacy-34 миграции (включая перестановку колонок), видимость ошибок и sink-порт."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import core.request_telemetry as rt
from core.request_telemetry import RequestTelemetryStore
from core.telemetry_hooks import TelemetryHooksMixin
from core.telemetry_sql import COLUMNS, INSERT_SQL, MIGRATION_COLUMNS, NAMES, make_row

LEGACY_34_COLUMNS = COLUMNS[:-7]
LEGACY_34_NAMES = tuple(name for name, _ in LEGACY_34_COLUMNS)
REORDERED_34_COLUMNS = tuple(reversed(LEGACY_34_COLUMNS))


def _rich_event(request_id: str = "req-rich", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "request_id": request_id,
        "model": "claude-sonnet",
        "backend_id": "agy",
        "route_mode": "passthrough",
        "status_code": 200,
        "stream": True,
        "prompt_tokens": 120,
        "completion_tokens": 30,
        "cached_tokens": 20,
        "total_tokens": 150,
        "usage_present": True,
        "turn_id": "turn-42",
        "canon_version": "v1",
        "history_digest_prefix": "a1b2c3d4e5f6",
        "fallback_count": 2,
        "retry_count": 3,
        "hash_mismatch_count": 1,
        "bridge_source": "hub-9882",
    }
    return {**base, **overrides}


def _make_store(
    db_path: Path, *, force_sqlite: bool, enabled: bool | None = True
) -> RequestTelemetryStore:
    return RequestTelemetryStore(
        str(db_path), force_sqlite=force_sqlite, autostart=False, enabled=enabled
    )


def _seed_legacy_table(
    db_path: Path, cols: tuple[tuple[str, str], ...], *, force_sqlite: bool
) -> None:
    schema = ", ".join(f"{name} {typ}" for name, typ in cols)
    col_names = [name for name, _ in cols]
    row_map = dict(
        zip(
            NAMES,
            make_row({"request_id": "legacy-34", "model": "m-old", "status_code": 200}),
            strict=True,
        )
    )
    values = tuple(row_map[name] for name in col_names)
    sql = f"INSERT INTO bridge_requests ({', '.join(col_names)}) VALUES ({', '.join('?' * len(col_names))})"
    if force_sqlite:
        con: Any = sqlite3.connect(str(db_path.with_suffix(".sqlite3")))
        con.execute(f"CREATE TABLE bridge_requests ({schema})")
        con.execute(sql, values)
        con.commit()
        con.close()
        return
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(str(db_path))
    con.execute(f"CREATE TABLE bridge_requests ({schema})")
    con.execute(sql, values)
    con.close()


def test_insert_sql_is_explicitly_named_for_all_columns() -> None:
    expected_cols = ", ".join(NAMES)
    assert INSERT_SQL.startswith(
        f"INSERT INTO bridge_requests ({expected_cols}) VALUES ("
    )
    assert len(LEGACY_34_COLUMNS) == 34
    assert len(COLUMNS) == 41
    assert [name for name, _ in MIGRATION_COLUMNS[-7:]] == [
        "turn_id",
        "canon_version",
        "history_digest_prefix",
        "fallback_count",
        "retry_count",
        "hash_mismatch_count",
        "bridge_source",
    ]


@pytest.mark.parametrize(
    ("force_sqlite", "expected_engine"), [(False, "duckdb"), (True, "sqlite3")]
)
def test_fresh_table_named_insert_and_payload_fields(
    tmp_path: Path, force_sqlite: bool, expected_engine: str
) -> None:
    if not force_sqlite:
        pytest.importorskip("duckdb")
    store = _make_store(
        tmp_path / expected_engine / "telemetry.duckdb", force_sqlite=force_sqlite
    )
    try:
        assert store.ensure_open() and store.engine == expected_engine
        assert store.record_request(_rich_event("req-1"))
        assert store.record_request(
            _rich_event(
                "req-2",
                turn_id="turn-43",
                fallback_count=1,
                retry_count=0,
                hash_mismatch_count=2,
            )
        )
        assert store.flush() == 2
        payload = store.get_telemetry_payload()
        assert (
            payload["engine"],
            payload["enabled"],
            payload["disabled"],
            payload["split_store"],
        ) == (expected_engine, True, False, False)
        assert payload["usage_log_errors"] == 0
        assert payload["spool_status"]["enabled"] is False
        summary = payload["summary"]
        assert (
            summary["fallback_count"],
            summary["retry_count"],
            summary["hash_mismatch_count"],
        ) == (3, 3, 3)
        by_id = {row["request_id"]: row for row in payload["recent_requests"]}
        assert by_id["req-1"]["turn_id"] == "turn-42"
        assert by_id["req-1"]["canon_version"] == "v1"
        assert by_id["req-1"]["history_digest_prefix"] == "a1b2c3d4e5f6"
        assert by_id["req-1"]["bridge_source"] == "hub-9882"
        assert (by_id["req-2"]["turn_id"], by_id["req-2"]["hash_mismatch_count"]) == (
            "turn-43",
            2,
        )
    finally:
        store.close()


@pytest.mark.parametrize(
    ("force_sqlite", "expected_engine"), [(False, "duckdb"), (True, "sqlite3")]
)
@pytest.mark.parametrize(
    "cols", [LEGACY_34_COLUMNS, REORDERED_34_COLUMNS], ids=["legacy34", "reordered34"]
)
def test_legacy_34_and_reordered_tables_upgrade_and_insert(
    tmp_path: Path,
    force_sqlite: bool,
    expected_engine: str,
    cols: tuple[tuple[str, str], ...],
) -> None:
    db_path = tmp_path / "db" / "legacy.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _seed_legacy_table(db_path, cols, force_sqlite=force_sqlite)
    store = _make_store(db_path, force_sqlite=force_sqlite)
    try:
        assert store.ensure_open() and store.engine == expected_engine
        assert store.record_request(_rich_event("new-after-upgrade"))
        assert store.flush() == 1
        rows = {
            row["request_id"]: row
            for row in store.get_telemetry_payload()["recent_requests"]
        }
        assert set(rows) == {"legacy-34", "new-after-upgrade"}
        assert (
            rows["legacy-34"]["model"] == "m-old"
            and rows["legacy-34"]["turn_id"] is None
        )
        assert rows["new-after-upgrade"]["model"] == "claude-sonnet"
        assert rows["new-after-upgrade"]["turn_id"] == "turn-42"
        assert rows["new-after-upgrade"]["hash_mismatch_count"] == 1
    finally:
        store.close()
    reopened = _make_store(db_path, force_sqlite=force_sqlite)
    try:
        assert reopened.ensure_open() and reopened.engine == expected_engine
        assert reopened.get_telemetry_payload()["summary"]["total_requests"] == 2
    finally:
        reopened.close()


def test_disabled_split_store_and_usage_log_errors_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disabled_store = _make_store(
        tmp_path / "off" / "t.duckdb", force_sqlite=False, enabled=False
    )
    off_payload = disabled_store.get_telemetry_payload()
    assert (off_payload["enabled"], off_payload["disabled"], off_payload["engine"]) == (
        False,
        True,
        "disabled",
    )

    locked_path = tmp_path / "split" / "t.duckdb"
    monkeypatch.setattr(
        rt,
        "duckdb",
        SimpleNamespace(connect=lambda *_a: (_ for _ in ()).throw(OSError("lock"))),
    )
    split_store = _make_store(locked_path, force_sqlite=False, enabled=True)
    try:
        assert split_store.ensure_open() and split_store.engine == "sqlite3"
        split_store._usage_log = SimpleNamespace(
            write_rows=lambda *_a: (_ for _ in ()).throw(RuntimeError("disk full")),
            status_snapshot=lambda: {"enabled": True, "usage_log_errors": 2},
            close=lambda: None,
        )
        assert split_store.record_request(_rich_event("split-1"))
        assert split_store.flush() == 1
        payload = split_store.get_telemetry_payload()
        assert payload["split_store"] is True and payload["disabled"] is False
        assert payload["usage_log_errors"] == 3
    finally:
        split_store.close()


def test_hooks_injectable_sink_without_mro_and_cross_bridge_fields() -> None:
    captured: list[dict[str, Any]] = []
    sink = SimpleNamespace(
        is_enabled=lambda: True, record_request=lambda ev: captured.append(ev) or True
    )

    class _StandaloneHandler(TelemetryHooksMixin):
        headers = {"User-Agent": "sub-bridge/1", "X-Turn-Id": "hdr-turn-9"}
        command = "POST"
        path = "/v1/chat/completions"
        client_address = ("127.0.0.1", 9887)
        _trace = SimpleNamespace(
            request_id="req-inj-1",
            canon_version="v1",
            history_digest_prefix="deadbeef",
            fallback_count=1,
            retry_count=2,
            hash_mismatch_count=3,
        )

    handler = _StandaloneHandler()
    handler.set_telemetry_sink(sink)
    handler._telemetry_begin()
    handler._telemetry_meta_request({"model": "claude-opus", "stream": True})
    handler._record_telemetry(status_code=200)
    assert len(captured) == 1
    ev = captured[0]
    assert (ev["request_id"], ev["turn_id"], ev["canon_version"]) == (
        "req-inj-1",
        "hdr-turn-9",
        "v1",
    )
    assert (
        ev["history_digest_prefix"],
        ev["fallback_count"],
        ev["retry_count"],
        ev["hash_mismatch_count"],
    ) == ("deadbeef", 1, 2, 3)


def test_legacy_sqlite_sibling_does_not_trigger_split_store_on_duckdb(
    tmp_path: Path,
) -> None:
    pytest.importorskip("duckdb")
    db = tmp_path / "legacy" / "t.duckdb"
    legacy = _make_store(db, force_sqlite=True, enabled=True)
    try:
        assert legacy.ensure_open() and legacy.engine == "sqlite3"
    finally:
        legacy.close()
    store = _make_store(db, force_sqlite=False, enabled=True)
    try:
        assert store.ensure_open() and store.engine == "duckdb"
        assert store.get_telemetry_payload()["split_store"] is False
    finally:
        store.close()
