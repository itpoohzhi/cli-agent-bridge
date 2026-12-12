"""Контракт схемы DuckDB/sqlite3: named INSERT_SQL, legacy-миграции (включая перестановку колонок), поля effort/account_id/plan, usage-JSONL и sink-порт."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import core.request_telemetry as rt
from core.request_telemetry import RequestTelemetryStore
from core.telemetry_hooks import TelemetryHooksMixin
from core.telemetry_sql import COLUMNS, INSERT_SQL, MIGRATION_COLUMNS, NAMES, SCHEMA, make_row, sanitize_scalar

LEGACY_34_COLUMNS = COLUMNS[:34]
LEGACY_34_NAMES = tuple(name for name, _ in LEGACY_34_COLUMNS)
REORDERED_34_COLUMNS = tuple(reversed(LEGACY_34_COLUMNS))


def _rich_event(request_id: str = "req-rich", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "request_id": request_id, "model": "claude-sonnet", "backend_id": "agy", "route_mode": "passthrough",
        "status_code": 200, "stream": True, "prompt_tokens": 120, "completion_tokens": 30, "cached_tokens": 20,
        "total_tokens": 150, "usage_present": True, "turn_id": "turn-42", "canon_version": "v1",
        "history_digest_prefix": "a1b2c3d4e5f6", "fallback_count": 2, "retry_count": 3, "hash_mismatch_count": 1,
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
    db_path: Path, cols: tuple[tuple[str, str], ...], *, force_sqlite: bool, request_id: str = "legacy-34"
) -> None:
    schema = ", ".join(f"{name} {typ}" for name, typ in cols)
    col_names = [name for name, _ in cols]
    row_map = dict(
        zip(
            NAMES,
            make_row({"request_id": request_id, "model": "m-old", "status_code": 200}),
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
    assert INSERT_SQL.startswith(f"INSERT INTO bridge_requests ({', '.join(NAMES)}) VALUES (")
    assert (len(LEGACY_34_COLUMNS), len(COLUMNS)) == (34, 50)
    assert (NAMES.count("egress_proxy"), SCHEMA.count("egress_proxy")) == (1, 1)
    assert all(f in NAMES and f in SCHEMA and (f, "VARCHAR") in COLUMNS and (f, "VARCHAR") in MIGRATION_COLUMNS for f in ("effort", "account_id", "plan"))
    assert ("total_credits", "DOUBLE") in COLUMNS and ("total_credits", "DOUBLE") in MIGRATION_COLUMNS
    assert [name for name, _ in MIGRATION_COLUMNS[-16:-9]] == "turn_id canon_version history_digest_prefix fallback_count retry_count hash_mismatch_count bridge_source".split()
    assert [name for name, _ in MIGRATION_COLUMNS[-9:-6]] == ["effort", "account_id", "plan"]
    assert MIGRATION_COLUMNS[-6] == ("total_credits", "DOUBLE")
    assert [name for name, _ in MIGRATION_COLUMNS[-5:]] == ["transport_kind", "ts_quality", "session_id", "skill_id", "event_type"]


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
        assert store.record_request(_rich_event("req-2", turn_id="turn-43", fallback_count=1, retry_count=0, hash_mismatch_count=2))
        assert store.flush() == 2
        payload = store.get_telemetry_payload()
        assert (payload["engine"], payload["enabled"], payload["disabled"], payload["split_store"]) == (expected_engine, True, False, expected_engine == "sqlite3")
        assert payload["usage_log_errors"] == 0
        assert payload["spool_status"]["enabled"] is False
        summary = payload["summary"]
        assert (summary["fallback_count"], summary["retry_count"], summary["hash_mismatch_count"]) == (3, 3, 3)
        by_id = {row["request_id"]: row for row in payload["recent_requests"]}
        assert by_id["req-1"]["turn_id"] == "turn-42"
        assert by_id["req-1"]["canon_version"] == "v1"
        assert by_id["req-1"]["history_digest_prefix"] == "a1b2c3d4e5f6"
        assert by_id["req-1"]["bridge_source"] == "hub-9882"
        assert (by_id["req-2"]["turn_id"], by_id["req-2"]["hash_mismatch_count"]) == ("turn-43", 2)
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
        # per-sink ACK: usage-лог упал, поэтому flush не подтверждает пачку (0) — строка ждёт повтора,
        # но в БД она уже записана и не потеряна (fail-open, DoD-1).
        assert split_store.flush() == 0
        payload = split_store.get_telemetry_payload()
        assert [row["request_id"] for row in payload["recent_requests"]] == ["split-1"]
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


@pytest.mark.parametrize("force_sqlite", [False, True], ids=["duckdb", "sqlite3"])
def test_legacy_41_migration_adds_auth_fields_idempotently(tmp_path: Path, force_sqlite: bool) -> None:
    """REQ-003: legacy-таблица без effort/account_id/plan мигрирует; старая строка NULL, новая обогащённая читается."""
    if not force_sqlite:
        pytest.importorskip("duckdb")
    db_path = tmp_path / "db" / "legacy41.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _seed_legacy_table(db_path, COLUMNS[:-4], force_sqlite=force_sqlite, request_id="legacy-41")
    store = _make_store(db_path, force_sqlite=force_sqlite)
    try:
        assert store.ensure_open()
        assert store.record_request(_rich_event("enriched", effort="high", account_id="acc-test-1", plan="business", egress_proxy=":10809 (xray UZ)"))
        assert store.flush() == 1
        store._migrate_schema(store._con, store.engine)  # повторная миграция идемпотентна: колонки уже на месте
        rows = {row["request_id"]: row for row in store.get_telemetry_payload()["recent_requests"]}
        assert (rows["legacy-41"]["effort"], rows["legacy-41"]["account_id"], rows["legacy-41"]["plan"]) == (None, None, None)
        assert (rows["enriched"]["effort"], rows["enriched"]["account_id"], rows["enriched"]["plan"], rows["enriched"]["egress_proxy"]) == ("high", "acc-test-1", "business", ":10809 (xray UZ)")
    finally:
        store.close()


def test_usage_jsonl_carries_auth_fields_and_redacts_secrets(tmp_path: Path) -> None:
    """REQ-003: usage.jsonl через стор/RotatingUsageLogWriter несёт effort/account_id/plan/egress_proxy; секреты редактируются."""
    usage_path = tmp_path / "usage" / "usage.jsonl"
    store = RequestTelemetryStore(str(tmp_path / "db" / "t.duckdb"), force_sqlite=True, autostart=False, enabled=True, usage_log_path=str(usage_path), usage_log_enabled=True)
    try:
        assert store.record_request(_rich_event("req-usage", effort="high", account_id="acc-test-1", plan="business", egress_proxy=":10809 (xray UZ)"))
        assert store.record_request(_rich_event("Bearer sk-usage-secret-123456"))
        assert store.flush() == 2 and store.usage_log_status()["enabled"] is True
    finally:
        store.close()
    raw = usage_path.read_text(encoding="utf-8")
    records = [json.loads(line) for line in raw.splitlines()]
    enriched = next(r for r in records if r["request_id"] == "req-usage")
    assert (enriched["effort"], enriched["account_id"], enriched["plan"], enriched["egress_proxy"]) == ("high", "acc-test-1", "business", ":10809 (xray UZ)")
    assert "sk-usage-secret" not in raw and "[REDACTED]" in raw
    assert sanitize_scalar("Bearer sk-usage-secret-123456") == "[REDACTED]"


@pytest.mark.parametrize("force_sqlite", [False, True], ids=["duckdb", "sqlite3"])
def test_total_credits_aggregates_recent_and_usage_jsonl(tmp_path: Path, force_sqlite: bool) -> None:
    if not force_sqlite:
        pytest.importorskip("duckdb")
    usage_path = tmp_path / "usage" / "usage.jsonl"
    store = RequestTelemetryStore(
        str(tmp_path / "db" / "credits.duckdb"),
        force_sqlite=force_sqlite,
        autostart=False,
        enabled=True,
        usage_log_path=str(usage_path),
        usage_log_enabled=True,
    )
    try:
        assert store.record_request(_rich_event("req-qoder", model="minimax-m4", backend_id="qoder-acp", prompt_tokens=0, completion_tokens=0, total_tokens=0, usage_present=False, total_credits=0.4195))
        assert store.record_request(_rich_event("req-noncredit", model="gpt-5", backend_id="codex"))
        assert store.flush() == 2
        payload = store.get_telemetry_payload()
        assert payload["summary"]["total_credits"] == pytest.approx(0.4195)
        for group_key in ("by_model", "by_backend", "by_client", "by_hour", "by_day", "by_role"):
            assert payload[group_key], group_key
            assert sum(row["total_credits"] for row in payload[group_key]) == pytest.approx(0.4195)
        recent = {row["request_id"]: row for row in payload["recent_requests"]}
        assert recent["req-qoder"]["total_credits"] == pytest.approx(0.4195)
        assert recent["req-noncredit"]["total_credits"] is None
    finally:
        store.close()
    records = [json.loads(line) for line in usage_path.read_text(encoding="utf-8").splitlines()]
    by_id = {r["request_id"]: r for r in records}
    assert by_id["req-qoder"]["total_credits"] == pytest.approx(0.4195)
    assert "total_credits" not in by_id["req-noncredit"]
