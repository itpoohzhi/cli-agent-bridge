"""E2E-контракт Stage 3: store + fanout + session index + payload и fallback."""
from __future__ import annotations
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import pytest
import core.telemetry_fanout as fanout_mod
from core.request_telemetry import RequestTelemetryStore
from core.telemetry_ack_store import load_ack_cursor
from core.telemetry_contracts import SinkName, SinkState
import core.telemetry_lifecycle as lc
from core.telemetry_spool import SpoolWriter, resolve_spool_config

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
        assert {"spool_lag_bytes", "rows_per_flush", "db_backend_configured", "db_backend_effective", "session_index"} <= set(payload)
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

def test_rw001_usage_sink_oserror_none_and_tail_recovery(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(fanout_mod.time, "monotonic", lambda: now[0])
    store = _store(tmp_path, spool_dir=str(tmp_path / "spool"), usage_log_enabled=True, usage_log_path=str(tmp_path / "u.jsonl"))
    try:
        assert store.ensure_open()
        real_writer = store._usage_log
        written_rows: list[int] = []
        fail = {"on": True}
        def _write(rows, names=None):
            if fail["on"]:
                raise OSError("disk io error")
            written_rows.append(len(rows))
            return real_writer.write_rows(rows, names)
        store._usage_log = SimpleNamespace(write_rows=_write, recover_tail_keys=real_writer.recover_tail_keys, status_snapshot=real_writer.status_snapshot, close=lambda: None)
        assert store.record_request(_event(1)) and store.flush() == 1
        assert _count(store) == 1 and store._stats["usage_log_errors"] == 1
        snap = store.runtime_snapshot()
        assert dict(snap.sink_states)["usage_jsonl"] == SinkState.DEGRADED_OVERFLOW.value
        assert dict(snap.sink_overflow_counts)["usage_jsonl"] == 1
        assert "e2e-1" not in store._fanout._runtimes[SinkName.USAGE_JSONL].tail_keys
        gaps = [json.loads(line) for line in (tmp_path / "spool" / "sink_overflow_gaps.jsonl").read_text().splitlines()]
        assert len(gaps) == 1 and gaps[0]["sink"] == "usage_jsonl"
        fail["on"], now[0] = False, 102.0
        assert store.record_request(_event(2)) and store.flush() == 1
        assert written_rows == [1] and dict(store.runtime_snapshot().sink_states)["usage_jsonl"] == SinkState.ACTIVE.value
        assert "e2e-2" in lc.UsageSinkAdapter(store).recover_tail_keys(10)
        store._usage_log = None
        assert store.record_request(_event(3)) and store.flush() == 1
        assert dict(store.runtime_snapshot().sink_states)["usage_jsonl"] == SinkState.DEGRADED_OVERFLOW.value
        assert "e2e-3" not in store._fanout._runtimes[SinkName.USAGE_JSONL].tail_keys
        cur = load_ack_cursor(str(tmp_path / "spool"), SinkName.USAGE_JSONL, store._fanout_key)
        assert cur is not None and cur.state is SinkState.DEGRADED_OVERFLOW
    finally:
        store.close()

def test_rw002_worker_lifecycle_and_zero_spawn_on_fail_or_close(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SESSION_INDEX_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("BRIDGE_TELEMETRY_SESSION_INDEX_DB", str(tmp_path / "idx.sqlite3"))
    (tmp_path / "sessions").mkdir()
    store = _store(tmp_path / "live", autostart=True, session_index_interval_s=0.05)
    workers = []
    try:
        for cycle in range(3):
            monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
            assert store.ensure_open() is True
            workers.append(store._session_worker)
            writer = store._thread
            assert store.record_request(_event(cycle)) and store.flush() == 1
            monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "false")
            assert store.ensure_open() is False
            assert store._fanout is None and store._session_worker is None and store._thread is writer
            assert workers[-1]._thread is not None and not workers[-1]._thread.is_alive()
            with pytest.raises(sqlite3.ProgrammingError):
                workers[-1]._store._conn.execute("SELECT 1")
    finally:
        store.close()
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
    assert store.ensure_open() is False and store._fanout is None and store._session_worker is None
    monkeypatch.setenv("BRIDGE_TELEMETRY_DB_BACKEND", "duckdb")
    monkeypatch.setattr("core.request_telemetry.duckdb", None)
    broken = RequestTelemetryStore(str(tmp_path / "broken" / "t.duckdb"), autostart=True)
    try:
        assert broken.ensure_open() is False
        assert (broken._ready, broken._fanout, broken._session_worker, broken._thread) == (False, None, None, None)
        assert broken.runtime_snapshot().db_backend_effective == "disabled"
        assert broken.runtime_snapshot().db_fallback_reason
    finally:
        broken.close()

def test_rw003_concurrent_slow_flush_and_spool_zero_writes_after_pause(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    spool_dir = tmp_path / "spool"
    store = _store(tmp_path, spool_dir=str(spool_dir), batch_size=1)
    try:
        assert store.ensure_open()
        writes: list[str] = []
        entered, real_insert = threading.Event(), store._insert
        def _slow_insert(batch):
            entered.set()
            time.sleep(0.08)
            real_insert(batch)
            writes.append(str(batch[0][0]))
        monkeypatch.setattr(store, "_insert", _slow_insert)
        assert store.record_request(_event(1)) and store.record_request(_event(2))
        SpoolWriter("agy-9887", resolve_spool_config({"spool_dir": str(spool_dir), "spool_enabled": True})).write_event(_event(3))
        worker = threading.Thread(target=store.flush)
        worker.start()
        assert entered.wait(timeout=1.0)
        monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "false")
        assert store.ensure_open() is False
        after_pause = list(writes)
        worker.join(timeout=2.0)
        assert not worker.is_alive() and writes == after_pause
        assert len(writes) == 1 and store._write_spool_events([_event(4)]) is None
        assert _count(store) == 1
    finally:
        store.close()

def test_rw004_bridges_flag_cold_start_and_live_toggle(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "0")
    db_dir = tmp_path / "cold"
    store = RequestTelemetryStore(str(db_dir / "t.duckdb"), force_sqlite=True, autostart=True)
    try:
        assert store.ensure_open() is False
        assert store.record_request(_event(1)) is False
        assert (store._ready, store._opened, store._fanout, store._session_worker, store._thread) == (False, False, None, None, None)
        assert not db_dir.exists()
        monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
        assert store.ensure_open() is True and store.record_request(_event(2)) is True
        assert store.flush() == 1 and _count(store) == 1
        monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "0")
        assert store.ensure_open() is False and store.record_request(_event(3)) is False
        assert store.flush() == 0 and _count(store) == 1
    finally:
        store.close()

def test_r3a_rw001_flush_once_preserves_queue_on_bridges_off(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    batch_size = 3
    store = _store(tmp_path, batch_size=batch_size)
    try:
        assert store.ensure_open()
        for i in range(2 * batch_size):
            assert store.record_request(_event(i))
        real_insert = store._insert
        def _flip_on_first(batch):
            monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "0")
            real_insert(batch)
        monkeypatch.setattr(store, "_insert", _flip_on_first)
        assert store._flush_once(max_batches=2) == batch_size
        assert store._queue.qsize() == batch_size and store._stats["dropped_events"] == 0
        monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
        monkeypatch.setattr(store, "_insert", real_insert)
        assert store.flush(max_batches=2) == batch_size and _count(store) == 2 * batch_size
    finally:
        store.close()

def _open_on(tmp_path: Path, mp: pytest.MonkeyPatch, **kw) -> RequestTelemetryStore:
    mp.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    mp.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    return _store(tmp_path, **kw)

def test_r4a_close_retries_after_pause_fail_and_bridges_off(tmp_path, monkeypatch):
    st = _open_on(tmp_path, monkeypatch, usage_log_enabled=True, usage_log_path=str(tmp_path / "u.jsonl"))
    assert st.ensure_open()
    orig_q, st._fanout.quiesce = st._fanout.quiesce, (lambda _t=1.0: False)
    st.close()
    assert st._closed and st._ready and st._con is not None and st._usage_log is not None and st._fanout is not None
    st._fanout.quiesce = orig_q
    with st._flush_lock:
        st.close()
    assert st._ready and st._con is not None and st._usage_log is not None and st.last_pause_outcome is not None and not st.last_pause_outcome.flush_lock_acquired
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "0")
    st.close()
    assert (st._ready, st._con, st._usage_log, st._fanout, st._session_worker) == (False, None, None, None, None)

def test_r4a_close_finalizes_storage_when_only_worker_close_fails(tmp_path, monkeypatch):
    st = _open_on(tmp_path, monkeypatch, usage_log_enabled=True, usage_log_path=str(tmp_path / "u.jsonl"))
    assert st.ensure_open()
    orig_wc, st._session_worker.close = st._session_worker.close, (lambda _t=1.0: False)
    st.close()
    assert (st._ready, st._con, st._usage_log, st._fanout) == (False, None, None, None) and st._session_worker is not None
    assert st.last_pause_outcome is not None and st.last_pause_outcome.worker_closed is False
    st._session_worker.close = orig_wc
    st.close()
    assert st._session_worker is None and st.last_pause_outcome is not None and st.last_pause_outcome.ok is True

@pytest.mark.parametrize("fail", (lambda _t=1.0: False, lambda _t=1.0: (_ for _ in ()).throw(RuntimeError("q"))))
def test_r4a_open_workers_preserves_fanout_on_rollback_fail(tmp_path, monkeypatch, fail):
    st = _open_on(tmp_path, monkeypatch)
    calls, allow = [0], [False]
    monkeypatch.setattr(lc, "TelemetryFanoutCoordinator", lambda *_a: SimpleNamespace(quiesce=lambda _t=1.0: (calls.__setitem__(0, calls[0] + 1), True if allow[0] else fail(_t))[1], set_session_index_summary=lambda _s: None))
    monkeypatch.setattr(lc, "SessionIndexWorker", lambda *_a: (_ for _ in ()).throw(RuntimeError("init boom")))
    with pytest.raises(RuntimeError, match="init boom"):
        st.ensure_open()
    assert st._fanout is not None and calls == [1]
    allow[0] = True
    st.close()
    assert st._fanout is None and not st._ready and st._con is None and calls == [2]

