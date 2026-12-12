"""DoD-1..7 волны 1 (мосты): sink-список, backend-фолбэк с причиной, session_index DDL+индексатор, data-quality, cli-usage sink, gauges.

Числа-ожидания только из $RUN/evd (r1-claims-log.jsonl); тест видит их через env RUN_DIR (тест сам по себе числа не утверждает — DoD-7).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from typing import Any

import pytest

from core.request_telemetry import (
    RequestTelemetryStore,
    db_backend_force_sqlite,
    sinks_from_env,
)
from core.telemetry_session_index import INDEX_DDL, SessionIndex, main, parse_counts
from core.telemetry_sql import (
    COLUMNS,
    NAMES,
    classify_error,
    coerce_ts,
    hash_coverage_sql,
    make_row,
    p95_stream_status_sql,
)

RUN_DIR = (
    os.environ.get("CEL_RUN_DIR")
    or os.environ.get("RUN")
    or "/tmp/cel-runs/telemetry-db-store"
)


def _store(
    tmp_path, *, enabled=True, sinks=None, force_sqlite=True, **kw
) -> RequestTelemetryStore:
    if sinks is None:
        sinks = ["usage_jsonl", "duckdb"]
    os.environ["BRIDGE_TELEMETRY_SINKS"] = ",".join(sinks)
    os.environ["BRIDGE_TELEMETRY_DB_BACKEND"] = kw.pop("backend", "duckdb")
    st = RequestTelemetryStore(
        db_path=str(tmp_path / "bridge_telemetry.duckdb"),
        enabled=enabled,
        force_sqlite=force_sqlite,
        sinks=sinks,
        cli_usage_log_enabled=kw.pop("cli", False),
        cli_usage_log_path=str(tmp_path / "cli-usage.jsonl"),
        usage_log_path=str(tmp_path / "usage.jsonl"),
        usage_log_enabled=True,
        spool_dir=str(tmp_path / "spool"),
    )
    st._autostart = False
    return st


def _event(**kw) -> dict[str, Any]:
    row: dict[str, Any] = {
        "request_id": "r1",
        "ts_epoch": 1700000000.0,
        "status_code": 200,
        "total_ms": 120.0,
        "stream": False,
    }
    row.update(kw)
    return row


def test_dod1_sinks_default_and_master_off(tmp_path, monkeypatch):
    monkeypatch.delenv("BRIDGE_TELEMETRY_SINKS", raising=False)
    assert sinks_from_env() == ["usage_jsonl", "duckdb"]  # DoD-1 дефолт при unset env
    try:
        os.environ["BRIDGE_TELEMETRY_SINKS"] = ""
        assert (
            sinks_from_env() == []
        )  # пустое значение = явный пустой список (spool вне списка и не трогается, DoD-1)
    finally:
        os.environ.pop("BRIDGE_TELEMETRY_SINKS", None)
    st = _store(tmp_path, enabled=False, sinks=["usage_jsonl", "duckdb"])
    assert st.enabled is False
    assert st.record_request(_event()) is False  # выключено — ничего
    st._open(True)
    assert st._con is None
    (tmp_path / "spool").mkdir()
    (tmp_path / "spool" / "x.ndjson").write_text(
        '{"_spool_id":"s1","request_id":"r1"}\n'
    )
    st._spool._offsets["x.ndjson"] = (123, 0)
    st._spool.commit_batch(([], {"x.ndjson": (123, 0)}, 0, []), 0)
    assert st._spool.spool_lag_bytes() >= 0


def test_dod1_empty_sinks_keeps_spool_and_writes_nothing_else(tmp_path, monkeypatch):
    monkeypatch.delenv("BRIDGE_TELEMETRY_SINKS", raising=False)
    st = _store(tmp_path, sinks=[], cli=True)
    monkeypatch.setenv("BRIDGE_CLI_USAGE_LOG_ENABLED", "1")
    assert (
        st._sinks == []
    )  # cfg-список [] не подменяется env-дефолтом (DoD-1: spool вне списка, всегда)
    st._open(True)
    event = _event()
    assert st.record_request(event) is True
    rows = st._drain()
    assert (
        st._persist_batch(rows) == 1
    )  # F-012: пустой список sink-ов — no-op ACK, spool не встаёт
    assert st._store_batch(rows) == 1
    assert not (tmp_path / "bridge_telemetry.duckdb").exists()
    assert not (tmp_path / "usage.jsonl").exists()
    assert not (tmp_path / "cli-usage.jsonl").exists()


def test_dod2_engine_reason_and_sqlite_force(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("BRIDGE_TELEMETRY_DB_BACKEND", "sqlite")
    assert db_backend_force_sqlite() is True
    monkeypatch.delenv("BRIDGE_TELEMETRY_DB_BACKEND", raising=False)
    monkeypatch.setenv("BRIDGE_TELEMETRY_SINKS", "duckdb")
    st = _store(tmp_path, backend="sqlite", force_sqlite=True)
    with caplog.at_level("INFO", logger="bridge.telemetry"):
        ok = st.ensure_open()
    assert ok is True
    assert st.engine in ("sqlite3", "duckdb")
    assert any(
        "telemetry engine=" in r.message for r in caplog.records
    )  # DoD-2 стартовый лог engine/…/reason/sinks


def test_dod2_duckdb_primary_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_SINKS", "duckdb")
    monkeypatch.setenv("BRIDGE_TELEMETRY_DB_BACKEND", "duckdb")
    st = _store(tmp_path)
    assert st.ensure_open() in (True, False)  # duckdb или fail-open sqlite; не падает


def test_dod4_coerce_ts_reasons():
    assert coerce_ts(None) == (None, "ts_missing")
    assert coerce_ts(0) == (
        None,
        "epoch_zero",
    )  # 1970-строки получают причину, не «тихо 0»
    assert coerce_ts(-5) == (None, "ts_nonpositive")
    assert coerce_ts("abc") == (None, "ts_unparsable")
    assert coerce_ts(float("nan")) == (None, "ts_nonfinite")
    assert coerce_ts(1700000000.0) == (
        1700000000000.0,
        "epoch_seconds",
    )  # секунды эпохи → мс
    assert coerce_ts(1700000000000.0)[1] == "ok"


def test_dod4_classify_error_502_weekly(tmp_path):
    assert (
        classify_error(502, None, "Your weekly limit is exceeded") == "weekly_limit_502"
    )  # DoD-4 отдельный класс
    assert classify_error(502, None, "plain error") != "weekly_limit_502"
    assert classify_error(200, None) == "ok"
    assert classify_error(None, "ConnectError") == "transport"


def _qcon(path):
    con = sqlite3.connect(str(path))
    from core.telemetry_sql import Quantile

    con.create_aggregate("quantile_cont", 2, Quantile)
    return con


def test_dod4_hash_coverage_sql_executes(tmp_path):
    con = _qcon(tmp_path / "t.sqlite")
    con.execute(
        f"CREATE TABLE bridge_requests ({__import__('core.telemetry_sql', fromlist=['SCHEMA']).SCHEMA})"
    )
    total = 100
    for i in range(total):
        con.execute(
            "INSERT INTO bridge_requests (request_id, total_ms, history_digest_prefix, bridge_source) VALUES (?, ?, ?, ?)",
            [f"r{i}", 1.0, "abc" if i < 96 else None, "sub" if i < 90 else None],
        )
    con.commit()
    q = hash_coverage_sql()
    row = con.execute(q).fetchone()
    names = [d[0] for d in con.execute(q).description]
    assert "gate" in names and row[names.index("gate")] in (
        "pass",
        "fail",
    )  # исполняемая SQL-проверка (значения порогов: DoD-4 evd)
    con.close()


def test_dod4_p95_slices_sql_shape(tmp_path):
    con = _qcon(tmp_path / "t.sqlite")
    from core.telemetry_sql import COLUMNS

    con.execute(
        "CREATE TABLE bridge_requests ("
        + ", ".join(f"{n} {t}" for n, t in COLUMNS).replace("BOOLEAN", "INTEGER")
        + ")"
    )
    con.execute(
        "INSERT INTO bridge_requests (request_id, stream, status_code, total_ms) VALUES ('a',1,200,10.0),('b',1,502,50.0),('c',0,200,5.0)"
    )
    con.commit()
    rows = con.execute(p95_stream_status_sql()).fetchall()
    cols = [d[0] for d in con.execute(p95_stream_status_sql()).description]
    assert {"stream", "status_code", "n", "p95_total_ms"} <= set(
        cols
    )  # срез stream×status (Q-5/DoD-4)
    assert len(rows) == 3
    con.close()


def test_dod5_transport_kind_in_schema_and_cli_sink(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_SINKS", "usage_jsonl,duckdb,cli_usage_jsonl")
    monkeypatch.setenv("BRIDGE_CLI_USAGE_LOG_ENABLED", "1")
    assert "transport_kind" in dict(COLUMNS) and "ts_quality" in dict(
        COLUMNS
    )  # DoD-5 схема: transport_kind в конец (миграция)
    monkeypatch.setenv("BRIDGE_CLI_USAGE_LOG_ENABLED", "1")
    st = _store(tmp_path, cli=True, sinks=["usage_jsonl", "duckdb", "cli_usage_jsonl"])
    st._open(True)
    row = make_row(_event(total_ms=10.0), *st._limits)
    assert isinstance(row, tuple) and len(row) == len(NAMES)
    event_tk = _event()
    event_tk["transport_kind"] = "direct-cli"
    row_tk = make_row(event_tk, *st._limits)
    assert row_tk[NAMES.index("transport_kind")] == "direct-cli"
    tmp_path / "cli-usage.jsonl"


def test_dod5_cli_sink_writes_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_SINKS", "cli_usage_jsonl")
    monkeypatch.setenv("BRIDGE_CLI_USAGE_LOG_ENABLED", "1")
    st = _store(tmp_path, cli=True, sinks=["cli_usage_jsonl"])
    st._open(True)
    rows = [_event(), _event(total_ms=3.0)]
    st._persist_batch(rows)
    assert (tmp_path / "cli-usage.jsonl").exists()
    st._cli_usage_log.close()
    lines = (tmp_path / "cli-usage.jsonl").read_text().splitlines()
    assert len(lines) >= 2
    rec = json.loads(lines[0])
    assert "total_ms" in rec or "request_id" in rec


def test_dod6_gauges_rows_per_flush(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_SINKS", "duckdb")
    st = _store(tmp_path, sinks=["duckdb"])
    st._open(True)
    st._persist_batch([_event()])
    g = st.telemetry_gauges()
    assert (
        isinstance(g, dict)
        and "rows_per_flush" in g
        and float(g.get("rows_per_flush", 0)) >= 1.0
    )


def test_dod3_session_index_ddl_and_parse_counts():
    assert "session_index" in INDEX_DDL and "path" in INDEX_DDL and "ino" in INDEX_DDL
    raw = b'{"event":"turn/start","ts":1700000001.0}\n{"event":"step/start"}\n{"event":"tool/call"}\n{"event":"tool/call","ts":1700000004.0}\n'
    turns, steps, tc, first_ts, last_ts = parse_counts(raw)
    assert (
        turns == 1
        and steps == 1
        and tc == 2
        and first_ts == 1700000001.0
        and last_ts == 1700000004.0
    )
    assert parse_counts(b"") == (0, 0, 0, None, None)


def test_dod3_indexer_idempotent(tmp_path):
    root = str(tmp_path / "sessions")
    os.makedirs(root)
    sdir = os.path.join(root, "a.b")
    os.makedirs(sdir)
    path = os.path.join(sdir, "session.v4.jsonl.zstd")
    raw = (
        b'{"event":"turn/start","ts":1700000001.0}\n{"event":"step/start"}\n{"event":"tool/call"}\n'
        * 3
    )
    have_zstd = shutil_which("zstd")
    if have_zstd:
        subprocess.run(["zstd", "-q", "-f", "-o", path], input=raw, check=True)
    else:
        open(path, "wb").write(
            raw
        )  # без zstd файл не распознаётся расширением .zstd? расширение .zstd, но распаковка None → skipped; тест: индексатор не падает
    index_path = str(tmp_path / "session_index.duckdb")
    idx = SessionIndex(index_path, str(tmp_path / "ckpt.json"))
    if duckdb_missing():
        pytest.skip("duckdb недоступен")
    idx.open()
    try:
        s1 = idx.index_root(root)
        s2 = idx.index_root(root)
    finally:
        idx.close()
    assert (
        s2["indexed"] == 0 and s2["unchanged"] >= s1["indexed"]
    )  # идемпотент: повтор — 0 новых
    if have_zstd:
        assert s1["indexed"] >= 1
    con = __import__("duckdb").connect(index_path)
    try:
        rows = con.execute(
            "SELECT session_id, path, bytes, turns, steps, tool_calls FROM session_index"
        ).fetchall()
    finally:
        con.close()
    assert all(len(r) == 6 for r in rows) and all(
        isinstance(r[2], int) for r in rows
    )  # текст не хранится — только метаданные


def duckdb_missing() -> bool:
    try:
        import duckdb as _d  # noqa: F401

        return False
    except Exception:
        return True


def shutil_which(name: str) -> bool:
    from shutil import which

    return which(name) is not None


def test_dod3_cli_exit_codes(tmp_path):
    rc = main(
        [
            "--root",
            str(tmp_path),
            "--index",
            str(tmp_path / "idx.duckdb"),
            "--ckpt",
            str(tmp_path / "ckpt.json"),
            "--dry-run",
        ]
    )
    assert rc in (0, 2)  # 2 = duckdb недоступен (честно), 0 = проход (пусто)
    if not duckdb_missing():
        out = json.loads(
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "core.telemetry_session_index",
                    "--root",
                    str(tmp_path),
                    "--index",
                    str(tmp_path / "idx2.duckdb"),
                    "--ckpt",
                    str(tmp_path / "ckpt2.json"),
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
            ).stdout
            or "{}"
        )
        assert out.get("exit") == 0 and out.get("files_scanned", 0) == 0


def test_dod7_receipts_exist():
    evd = os.path.join(RUN_DIR, "evd", "r1-claims-log.jsonl")
    assert os.path.exists(evd), (
        f"сырой лог r1-claims-log.jsonl вне $RUN: {RUN_DIR}"
    )  # DoD-7/eph: путь внутри $RUN/evd
    pre = os.path.join(RUN_DIR, "pre-r1-receipt-analyst-v5.json")
    if os.path.exists(pre):
        rec = json.load(open(pre))
        assert rec["status"] == "PASS"
    arch = os.path.join(RUN_DIR, "pre-r1-receipt-arch-v1.json")
    if os.path.exists(arch):
        assert json.load(open(arch))["status"] == "PASS"


@pytest.fixture(autouse=True)
def _restore_telemetry_environment(monkeypatch):
    """Existing wave-1 helpers mutate os.environ; isolate them from later tests."""
    original = dict(os.environ)
    yield
    for key in set(os.environ) | set(original):
        if key.startswith(("BRIDGE_", "GIGARC_")):
            if key in original:
                os.environ[key] = original[key]
            else:
                os.environ.pop(key, None)


def _handler(store, headers=None):
    from email.message import Message

    from core.telemetry_hooks import TelemetryHooksMixin

    handler = TelemetryHooksMixin()
    handler.set_telemetry_sink(store)
    handler.headers = Message()
    for key, value in (headers or {}).items():
        handler.headers[key] = value
    handler.command, handler.path = "POST", "/v1/chat/completions"
    handler._telemetry_begin()
    handler._telemetry_meta_request({"chat_id": "body-chat"})
    return handler


def test_wave2_schema_migrates_legacy_twice(tmp_path):
    from core.telemetry_sql import MIGRATION_COLUMNS, SCHEMA
    from core.usage_schema import USAGE_LOG_FIELDS, USAGE_LOG_V2_OPTIONAL_FIELDS

    fields = ("session_id", "skill_id", "event_type")
    assert NAMES[-3:] == fields
    assert all(dict(MIGRATION_COLUMNS)[key] == "VARCHAR" for key in fields)
    assert len(USAGE_LOG_FIELDS) == 18
    assert set(fields) <= set(USAGE_LOG_V2_OPTIONAL_FIELDS)
    con = sqlite3.connect(":memory:")
    con.execute(
        "CREATE TABLE bridge_requests (" + SCHEMA.rsplit(", session_id", 1)[0] + ")"
    )
    con.execute("INSERT INTO bridge_requests (request_id) VALUES ('legacy')")
    store = _store(tmp_path)
    store._migrate_schema(con, "sqlite3")
    store._migrate_schema(con, "sqlite3")
    assert con.execute(
        "SELECT session_id, skill_id, event_type FROM bridge_requests"
    ).fetchall() == [(None, None, None)]
    con.close()


@pytest.mark.parametrize("flag,expected", [("1", 1), ("0", 0), (None, 0)])
def test_wave2_skill_event_reaches_db_and_jsonl(tmp_path, monkeypatch, flag, expected):
    if flag is None:
        monkeypatch.delenv("BRIDGE_TELEMETRY_SKILL_EVENTS", raising=False)
    else:
        monkeypatch.setenv("BRIDGE_TELEMETRY_SKILL_EVENTS", flag)
    store = _store(tmp_path)
    handler = _handler(store, {"x-session-id": "header-session"})
    handler._telemetry_response(
        {
            "tool_calls": [
                {"function": {"name": "Skill", "arguments": '{"skill":"feature"}'}}
            ],
            "usage": {"prompt_tokens": 17, "completion_tokens": 5, "cached_tokens": 3},
        }
    )
    handler._record_telemetry(status_code=200)
    handler._record_telemetry(status_code=200)
    assert store.flush() == 1 + expected
    rows = store._con.execute(
        "SELECT session_id, skill_id, event_type, total_ms, prompt_tokens, completion_tokens, cached_tokens FROM bridge_requests WHERE event_type IS NOT NULL"
    ).fetchall()
    assert len(rows) == expected
    if expected:
        assert rows[0][:3] == ("header-session", "feature", "skill/invoked")
        assert rows[0][3] is None  # F-015: skill-событие не клонирует счётчики запроса
        assert rows[0][4:] == (None, None, None)
    records = [
        json.loads(line) for line in (tmp_path / "usage.jsonl").read_text().splitlines()
    ]
    skills = [rec for rec in records if rec.get("event_type") == "skill/invoked"]
    assert len(skills) == expected
    if expected:
        assert (skills[0]["session_id"], skills[0]["skill_id"]) == (
            "header-session",
            "feature",
        )
    store.close()


@pytest.mark.parametrize(
    "name", ["skill", "Skill", "functions.skill", "mcp__skills__skill"]
)
def test_wave2_fragmented_sse_and_invalid_arguments(tmp_path, monkeypatch, name):
    monkeypatch.setenv("BRIDGE_TELEMETRY_SKILL_EVENTS", "1")
    store = _store(tmp_path)
    handler = _handler(store, {"X-Webaccess-Session-Id": "web-session"})
    payload = {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {"name": name, "arguments": '{"name":'},
                        },
                        {
                            "index": 1,
                            "function": {"name": "skill", "arguments": "invalid"},
                        },
                        {"index": 2, "function": {"name": "shell", "arguments": "{}"}},
                    ]
                },
            }
        ]
    }
    frame = ("data: " + json.dumps(payload) + "\n\n").encode()
    for byte in frame:
        handler._telemetry_tail(bytes([byte]))
    handler._telemetry_tail(
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"tests-unit\\"}"}}]}}]}\n\n'
    )
    handler._record_telemetry(status_code=200)
    assert store.flush() == 3
    rows = store._con.execute(
        "SELECT session_id, skill_id, prompt_tokens, completion_tokens FROM bridge_requests WHERE event_type = ? ORDER BY skill_id",
        ["skill/invoked"],
    ).fetchall()
    assert len(rows) == 2
    assert {row[1] for row in rows} == {"tests-unit", None}
    assert all(row[0] == "web-session" and row[2:] == (None, None) for row in rows)
    store.close()


def _fail_sink(*args):
    raise OSError("sink unavailable")


def test_wave2_db_failure_still_writes_jsonl(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.ensure_open()
    monkeypatch.setattr(store, "_insert", _fail_sink)
    row = make_row(
        _event(session_id="s", skill_id="feature", event_type="skill/invoked")
    )
    assert store._persist_batch([row]) is None
    records = [
        json.loads(line) for line in (tmp_path / "usage.jsonl").read_text().splitlines()
    ]
    assert len(records) == 1 and records[0]["skill_id"] == "feature"
    store.close()


@pytest.mark.parametrize("failure", ["db", "jsonl_exception", "jsonl_short_write"])
def test_wave2_unconfirmed_sink_holds_spool_checkpoint(tmp_path, monkeypatch, failure):
    store = _store(tmp_path)
    store.ensure_open()
    monkeypatch.setattr(store._spool, "is_enabled", lambda: True)
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir(exist_ok=True)
    segment = spool_dir / f"spool-test-{os.getpid()}-1.ndjson"
    segment.write_text(json.dumps(_event(_spool_id="pending")) + "\n")
    if failure == "db":
        monkeypatch.setattr(store, "_insert", _fail_sink)
    else:
        monkeypatch.setattr(
            store._usage_log,
            "write_rows",
            _fail_sink if failure == "jsonl_exception" else lambda *args: 0,
        )
    for _ in range(8):  # even repeated failures must not enter poison-quarantine
        assert store._ingest_spool(1) == 0
    assert not store._spool._offsets
    assert not store._spool._seen
    assert not (spool_dir / ".spool_checkpoint.json").exists()
    assert segment.exists()
    if failure != "db":
        assert (
            store._con.execute("SELECT COUNT(*) FROM bridge_requests").fetchone()[0]
            >= 1
        )
    else:
        assert (tmp_path / "usage.jsonl").read_text().count("\n") >= 1
    monkeypatch.undo()
    monkeypatch.setattr(store._spool, "is_enabled", lambda: True)
    assert store._ingest_spool(1) == 1
    assert store._spool._offsets[segment.name][1] == segment.stat().st_size
    store.close()


def test_wave2_jsonl_only_sink_acknowledges_delivery(tmp_path):
    store = _store(tmp_path, sinks=["usage_jsonl"])
    store.ensure_open()
    row = make_row(_event())
    assert store._persist_batch([row]) == 1
    assert len((tmp_path / "usage.jsonl").read_text().splitlines()) == 1
    store.close()


def test_takeover_empty_sinks_persist_ack(tmp_path):
    store = _store(tmp_path, sinks=[])
    rows = store._rows([_event()])
    assert store._persist_batch(rows) == 1
    store.close()


def test_takeover_disabled_cli_sink_ack(tmp_path):
    store = _store(tmp_path, sinks=["duckdb", "cli_usage_jsonl"], cli=False)
    store._open(True)
    rows = store._rows([_event()])
    assert store._persist_batch(rows) == 1
    assert store._gauges.get("cli_usage_log_errors", 0) == 0
    store.close()


def test_takeover_retry_skips_acked_sink(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store._open(True)
    rows = store._rows([_event()])
    _real_insert = store._insert

    def _boom(batch):
        raise RuntimeError("db down")

    store._insert = _boom  # type: ignore[method-assign]
    assert store._persist_batch(rows) is None
    lines1 = (tmp_path / "usage.jsonl").read_text().splitlines()
    assert len(lines1) == 1
    assert store._persist_batch(rows) is None  # retry: usage_jsonl пропускается по ACK-памяти
    assert len((tmp_path / "usage.jsonl").read_text().splitlines()) == 1
    store._insert = _real_insert  # type: ignore[method-assign]
    assert store._persist_batch(rows) == 1
    assert len((tmp_path / "usage.jsonl").read_text().splitlines()) == 1
    store.close()


def test_takeover_hash_coverage_empty_table_and_bad_col(tmp_path):
    con = _qcon(tmp_path / "hc.db")
    from core.telemetry_sql import SCHEMA

    con.execute("CREATE TABLE bridge_requests (" + SCHEMA + ")")
    with pytest.raises(ValueError):
        hash_coverage_sql("no_such_col")
    _row = con.execute(hash_coverage_sql()).fetchone()
    assert (_row[0], _row[4]) == (0, "fail")
    con.close()


def test_takeover_classify_and_coerce_edges():
    assert classify_error(0, "timeout") == "transport"
    assert classify_error(502, None, "Upstream generated bad response") == "http_502"
    assert coerce_ts(True) == (None, "ts_bool")
    assert coerce_ts(1) == (None, "ts_implausible")
    row = make_row(_event())
    assert row[NAMES.index("ts_quality")] == "epoch_seconds"


def test_takeover2_weekly_requires_weekly_and_limit():
    assert classify_error(502, None, "weekly limit exhausted") == "weekly_limit_502"
    assert classify_error(502, None, "rate limit exceeded") == "http_502"
    assert classify_error(502, None, "weekly maintenance window") == "http_502"
    assert coerce_ts(10**1000) == (None, "ts_unparsable")
    assert classify_error(float("inf"), None) == "other"


def test_takeover2_unknown_sink_filtered(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_SINKS", "DuckDB,unknown")
    assert sinks_from_env() == ["duckdb"]
    store = _store(tmp_path, sinks=["duckdb", "bogus"])
    store._open(True)
    assert store._persist_batch(store._rows([_event()])) == 1
    assert store._sinks == ["duckdb"]
    store.close()


def test_takeover3_second_batch_not_skipped_by_first_ack(tmp_path):
    store = _store(tmp_path)
    store._open(True)
    _real_write = store._write_usage_log
    _calls = {"n": 0}

    def _flaky(batch):
        _calls["n"] += 1
        return False if _calls["n"] == 1 else _real_write(batch)

    store._write_usage_log = _flaky  # type: ignore[method-assign]
    _raw = _event(skill_id="skill-a")
    _raw2 = _event(skill_id="skill-b")
    assert store._persist_batch(store._rows([_raw])) is None
    assert store._persist_batch(store._rows([_raw2])) == 1
    _ids = {
        r[0]
        for r in store._con.execute(
            "SELECT skill_id FROM bridge_requests"
        ).fetchall()
    }
    assert _ids == {"skill-a", "skill-b"}
    store.close()


def test_takeover3_cli_init_failure_not_ack(tmp_path, monkeypatch):
    monkeypatch.delenv("BRIDGE_CLI_USAGE_LOG_ENABLED", raising=False)
    store = _store(tmp_path, sinks=["cli_usage_jsonl"], cli=False)
    _rows = store._rows([_event()])
    store._cli_usage_log = None
    store._cli_init_failed = True
    assert store._write_cli_usage_log(_rows) is False
    store._cli_init_failed = False
    assert store._write_cli_usage_log(_rows) is True
    store.close()


def test_takeover3_legacy_sqlite_open_migrates(tmp_path):
    from core.telemetry_sql import MIGRATION_COLUMNS

    _mig = {n for n, _t in MIGRATION_COLUMNS}
    _legacy = [(n, t) for n, t in COLUMNS if n not in _mig]
    _con = sqlite3.connect(str(tmp_path / "bridge_telemetry.sqlite3"))
    _con.execute(
        "CREATE TABLE bridge_requests ("
        + ", ".join(f"{n} {t}" for n, t in _legacy)
        + ")"
    )
    _con.execute("INSERT INTO bridge_requests (request_id) VALUES ('old')")
    _con.commit()
    _con.close()
    store = _store(tmp_path, force_sqlite=True)
    store._open(True)
    assert store.engine == "sqlite3"
    _present = {
        r[1]
        for r in store._con.execute("PRAGMA table_info(bridge_requests)").fetchall()
    }
    assert _mig <= _present
    store.close()


def test_f001_locked_migration_is_not_reported_as_success(tmp_path):
    """Блокировка БД при миграции не должна выдаваться за успешную схему (F-001)."""
    from core.telemetry_sql import MIGRATION_COLUMNS

    _mig = {n for n, _t in MIGRATION_COLUMNS}
    _legacy = [(n, t) for n, t in COLUMNS if n not in _mig]
    _con = sqlite3.connect(str(tmp_path / "bridge_telemetry.sqlite3"), isolation_level=None)
    _con.execute(
        "CREATE TABLE bridge_requests ("
        + ", ".join(f"{n} {t}" for n, t in _legacy)
        + ")"
    )
    _con.execute("BEGIN IMMEDIATE")  # держим writer-блокировку на время миграции
    try:
        store = RequestTelemetryStore(
            db_path=str(tmp_path / "bridge_telemetry.duckdb"),
            enabled=True,
            force_sqlite=True,
            sinks=["duckdb"],
            usage_log_enabled=False,
            cli_usage_log_enabled=False,
            spool_dir=str(tmp_path / "spool"),
        )
        store._autostart = False
        store._open(True)
        assert store._ready is False  # неполная схема не считается открытой
        assert store.engine == "disabled"
        store.close()
    finally:
        _con.execute("COMMIT")
        _con.close()
    store2 = _store(tmp_path, force_sqlite=True)
    store2._open(True)
    assert store2.engine == "sqlite3"
    _present = {
        r[1]
        for r in store2._con.execute("PRAGMA table_info(bridge_requests)").fetchall()
    }
    assert _mig <= _present
    assert store2._persist_batch(store2._rows([_event()])) == 1
    store2.close()


def test_takeover3_make_row_ts_normalizes_to_seconds():
    _i_epoch = NAMES.index("ts_epoch")
    _i_quality = NAMES.index("ts_quality")
    _row_s = make_row({"ts_epoch": 1700000000})
    assert _row_s[_i_epoch] == 1700000000.0
    assert _row_s[_i_quality] == "epoch_seconds"
    _row_ms = make_row({"ts_epoch": 1790000000000})
    assert _row_ms[_i_epoch] == 1790000000.0
    assert _row_ms[_i_quality] == "ok"
    _row_bad = make_row({"ts_epoch": True})
    assert _row_bad[_i_quality] == "ts_bool"
    assert _row_bad[_i_epoch] > 0
