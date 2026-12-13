"""W09: lock-free runtime-срез, совместимый payload и отсутствие утечек секретов."""

import json
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from types import SimpleNamespace
import pytest
from core import runtime_env
from core.request_telemetry import RequestTelemetryStore
from core.telemetry_contracts import MetricsSnapshot
from core.telemetry_hooks import TelemetryHooksMixin
import core.telemetry_lifecycle as lifecycle_mod
from core.telemetry_lifecycle import PauseOutcome, UsageSinkAdapter, bridges_flag_enabled, open_telemetry_workers, pause_telemetry_workers
from core.telemetry_query import TelemetryReader

LEGACY_KEYS = {
    "enabled", "disabled", "engine", "split_store", "db_path", "window_hours", "generated_at",
    "dropped_events", "prune_errors", "usage_log_errors", "queue_size", "spool_status", "summary",
    "by_model", "by_backend", "by_client", "by_hour", "by_day", "by_role", "recent_requests",
    "prompt_anomalies", "anomalies_candidates_truncated", "usage_log", "architecture_flow",
}


class _Reader(TelemetryReader):
    def ensure_open(self) -> bool:
        return False


class _SnapshotProvider:
    def __init__(self, snapshot: MetricsSnapshot) -> None:
        self._snapshot = snapshot

    def get_snapshot(self) -> MetricsSnapshot:
        return self._snapshot


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def is_enabled(self) -> bool:
        return True

    def record_request(self, event: dict[str, Any]) -> None:
        self.events.append(event)


class _Hooks(TelemetryHooksMixin):
    def __init__(self, canary: str) -> None:
        self.headers = {"Authorization": f"Bearer {canary}", "User-Agent": "w09-test/1"}
        self.command, self.path, self.client_address = "POST", "/v1/chat/completions", ("127.0.0.1", 1234)
        self.set_telemetry_sink(_Sink())


def test_snapshot_read_is_lock_free() -> None:
    store = _Reader(":memory:", {})
    snapshot = MetricsSnapshot(spool_lag_bytes=123, rows_per_flush=7)
    store.set_snapshot_provider(_SnapshotProvider(snapshot))
    result: list[dict[str, Any]] = []
    with store._db_lock:
        thread = threading.Thread(target=lambda: result.append(store.get_telemetry_payload()))
        thread.start()
        thread.join(timeout=1.0)
        assert not thread.is_alive(), "runtime snapshot blocked on _db_lock"
        assert result[0]["spool_lag_bytes"] == 123
        assert result[0]["rows_per_flush"] == 7


def test_payload_contract_has_new_and_legacy_keys() -> None:
    snapshot = MetricsSnapshot(
        spool_lag_bytes=321, rows_per_flush=9, db_backend_configured="duckdb",
        db_backend_effective="sqlite3", db_fallback_used=True, db_fallback_reason="missing_extension",
        sink_states={"stdout": "ok"}, sink_overflow_counts={"stdout": 2},
    )
    store = _Reader(":memory:", {})
    store.set_snapshot_provider(_SnapshotProvider(snapshot))
    payload = store.get_telemetry_payload()
    assert LEGACY_KEYS <= payload.keys()
    expected = {
        "spool_lag_bytes": 321, "rows_per_flush": 9, "db_backend_configured": "duckdb",
        "db_backend_effective": "sqlite3", "db_fallback_used": True,
        "db_fallback_reason": "missing_extension", "sink_states": {"stdout": "ok"},
        "sink_overflow_counts": {"stdout": 2},
    }
    assert {key: payload[key] for key in expected} == expected
    assert payload["quality_audit"] == asdict(snapshot.quality)
    assert payload["session_index"] == asdict(snapshot.session_index)
    assert payload["spool_status"]["spool_lag_bytes"] == 321


def test_502_error_type_and_canary_secrets_do_not_leak() -> None:
    canary = "sk-canary-w09-secret"
    hooks = _Hooks(canary)
    hooks._telemetry_begin()
    error = {"error": {"type": "bad_gateway", "message": canary}}
    body = json.dumps(error).encode()
    hooks._telemetry_error_response(502, error, body)
    events = hooks._telemetry_sink.events
    assert len(events) == 1
    event = events[0]
    assert (event["status_code"], event["error_type"], event["auth_mode"]) == (502, "bad_gateway", "bearer")
    assert canary not in json.dumps(event)


def test_hooks_module_line_budget() -> None:
    assert len(Path("core/telemetry_hooks.py").read_text().splitlines()) <= 285
    assert len(Path("core/telemetry_lifecycle.py").read_text().splitlines()) <= 150


def test_runtime_snapshot_redacts_failed_backend_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    canary = "sk-ant-secret-backend-canary-999"
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_DB_BACKEND", "duckdb")
    monkeypatch.setattr("core.request_telemetry.duckdb", SimpleNamespace(connect=lambda *_a: (_ for _ in ()).throw(RuntimeError(f"Authorization: Bearer {canary}"))))
    store = RequestTelemetryStore(str(tmp_path / "fail" / "t.duckdb"), autostart=False)
    try:
        assert store.ensure_open() is False
        snap = store.runtime_snapshot()
        payload = store.get_telemetry_payload()
        assert snap.db_backend_effective == "disabled" and payload["db_backend_effective"] == "disabled"
        assert snap.db_fallback_reason and canary not in snap.db_fallback_reason
        assert canary not in json.dumps(payload)
    finally:
        store.close()


def test_bridges_dynamic_config_and_usage_sink_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "dynamic.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv("BRIDGE_TELEMETRY_BRIDGES", raising=False)
    runtime_env._SNAPSHOTS.clear()
    assert bridges_flag_enabled() is True
    cfg.write_text(json.dumps({"BRIDGE_TELEMETRY_BRIDGES": False}), encoding="utf-8")
    runtime_env._SNAPSHOTS.clear()
    assert bridges_flag_enabled() is False
    cfg.write_text(json.dumps({"BRIDGE_TELEMETRY_BRIDGES": True}), encoding="utf-8")
    runtime_env._SNAPSHOTS.clear()
    assert bridges_flag_enabled() is True
    bumps: list[str] = []
    host = SimpleNamespace(_usage_log=None, _rows=lambda evs: [(e.get("request_id"),) for e in evs], _bump=lambda k, n=1: bumps.append(k))
    sink = UsageSinkAdapter(host)
    assert sink.write_batch([{"request_id": "r1"}]) == 0 and sink.recover_tail_keys(5) == frozenset()
    host._usage_log = SimpleNamespace(write_rows=lambda *_a: (_ for _ in ()).throw(OSError("boom")), recover_tail_keys=lambda _n: frozenset({"r1"}))
    with pytest.raises(OSError, match="boom"):
        sink.write_batch([{"request_id": "r1"}])
    assert bumps == ["usage_log_errors"] and sink.recover_tail_keys(5) == frozenset({"r1"})


def test_r3a_rw003_flush_lock_timeout_reports_incomplete_barrier_and_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    store = RequestTelemetryStore(str(tmp_path / "t.duckdb"), force_sqlite=True, autostart=False)
    try:
        assert store.ensure_open() and store.record_request({"request_id": "r1", "source_id": "b", "endpoint": "/v1", "status": "200"})
        assert store.flush() == 1
        before = int(store._con.execute("SELECT COUNT(*) FROM bridge_requests").fetchone()[0])
        store._flush_lock.acquire()
        try:
            monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "0")
            outcome = store._pause(timeout_s=0.05)
            assert isinstance(outcome, PauseOutcome) and not outcome and outcome.ok is False
            assert outcome.flush_lock_acquired is False and "flush_lock" in outcome.error
            assert store._was_enabled is True and store._fanout is not None and store._session_worker is not None
            assert store.last_pause_outcome == outcome and store._stats["pause_errors"] == 1
        finally:
            store._flush_lock.release()
        done = store._pause(timeout_s=0.5)
        assert done and done.ok is True and done.flush_lock_acquired is True
        assert store._was_enabled is False and store._fanout is None and store._session_worker is None
        assert store.record_request({"request_id": "r2", "source_id": "b", "endpoint": "/v1", "status": "200"}) is False
        assert store.flush() == 0 and int(store._con.execute("SELECT COUNT(*) FROM bridge_requests").fetchone()[0]) == before
    finally:
        store.close()


def test_r3a_rw004_pause_outcome_propagates_worker_errors_and_recovers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    bad_fanout = SimpleNamespace(quiesce=lambda _t: (_ for _ in ()).throw(RuntimeError("quiesce boom")))
    bad_worker = SimpleNamespace(close=lambda _t: (_ for _ in ()).throw(OSError("close boom")))
    lock = threading.Lock()
    lock.acquire()
    try:
        direct = pause_telemetry_workers(bad_fanout, bad_worker, lock, timeout_s=0.02)
        assert direct == PauseOutcome(False, False, False, False, direct.error)
        assert "quiesce boom" in direct.error and "close boom" in direct.error and "flush_lock" in direct.error
    finally:
        lock.release()
    store = RequestTelemetryStore(str(tmp_path / "t2.duckdb"), force_sqlite=True, autostart=False)
    try:
        assert store.ensure_open()
        orig_q, orig_c = store._fanout.quiesce, store._session_worker.close
        monkeypatch.setattr(store._fanout, "quiesce", lambda _t=1.0: (_ for _ in ()).throw(RuntimeError("q-err")))
        monkeypatch.setattr(store._session_worker, "close", lambda _t=1.0: (_ for _ in ()).throw(OSError("c-err")))
        monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "0")
        store._flush_lock.acquire()
        try:
            failed = store._pause(timeout_s=0.03)
            assert not failed and (failed.quiesced, failed.worker_closed, failed.flush_lock_acquired) == (False, False, False)
            assert "q-err" in failed.error and "c-err" in failed.error and "flush_lock" in failed.error
            assert store._was_enabled is True and store._fanout is not None and store._session_worker is not None
            assert store.last_pause_outcome == failed and store._stats["pause_errors"] >= 1
        finally:
            store._flush_lock.release()
        monkeypatch.setattr(store._fanout, "quiesce", orig_q)
        monkeypatch.setattr(store._session_worker, "close", orig_c)
        assert store.ensure_open() is False
        assert store._was_enabled is False and store._fanout is None and store._session_worker is None
        assert store.last_pause_outcome is not None and store.last_pause_outcome.ok is True
    finally:
        store.close()


def test_r3a_rw005_open_workers_quiesces_fanout_on_worker_init_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[SimpleNamespace] = []
    def _make_fanout(*_args: Any) -> Any:
        inst = SimpleNamespace(quiesced=0, set_session_index_summary=lambda _s: None)
        inst.quiesce = lambda _t=0.5: setattr(inst, "quiesced", inst.quiesced + 1) or True
        created.append(inst)
        return inst
    monkeypatch.setattr(lifecycle_mod, "TelemetryFanoutCoordinator", _make_fanout)
    monkeypatch.setattr(lifecycle_mod, "SessionIndexWorker", lambda *_a: (_ for _ in ()).throw(RuntimeError("worker init fail")))
    sink: Any = SimpleNamespace(sink_name="usage", write_batch=lambda _e: 0, recover_tail_keys=lambda _n: frozenset())
    for _ in range(3):
        with pytest.raises(RuntimeError, match="worker init fail"):
            open_telemetry_workers(str(tmp_path / "spool"), lambda _e: 0, sink, {})
    assert len(created) == 3 and [item.quiesced for item in created] == [1, 1, 1]


def test_r3a_rw002_barrier_blocks_reopen_during_quiesce(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    store = RequestTelemetryStore(str(tmp_path / "b1.duckdb"), force_sqlite=True, autostart=False)
    try:
        assert store.ensure_open()
        entered, release, opened = threading.Event(), threading.Event(), [0]
        orig_q, orig_open = store._fanout.quiesce, store._open_once
        monkeypatch.setattr(store._fanout, "quiesce", lambda t=1.0: (entered.set(), release.wait(2.0), orig_q(t))[2])
        monkeypatch.setattr(store, "_open_once", lambda: (opened.__setitem__(0, opened[0] + 1), orig_open())[1])
        monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "0")
        t1 = threading.Thread(target=store.ensure_open)
        t1.start()
        assert entered.wait(timeout=1.0)
        monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
        t2_res: list[bool] = []
        t2 = threading.Thread(target=lambda: t2_res.append(store.ensure_open()))
        t2.start()
        time.sleep(0.05)
        assert t2.is_alive() and opened[0] == 0
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert not t1.is_alive() and not t2.is_alive() and t2_res == [True] and opened[0] == 1
    finally:
        store.close()


def test_r3a_rw002_barrier_blocks_close_and_usage_log_until_pause_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    store = RequestTelemetryStore(str(tmp_path / "b2.duckdb"), force_sqlite=True, autostart=False, usage_log_enabled=True, usage_log_path=str(tmp_path / "u.jsonl"))
    try:
        assert store.ensure_open()
        entered, release, usage_closed = threading.Event(), threading.Event(), []
        orig_wc, orig_uc = store._session_worker.close, store._usage_log.close
        monkeypatch.setattr(store._session_worker, "close", lambda t=1.0: (entered.set(), release.wait(2.0), orig_wc(t))[2])
        monkeypatch.setattr(store._usage_log, "close", lambda: (usage_closed.append(release.is_set()), orig_uc())[1])
        t1 = threading.Thread(target=store._pause)
        t1.start()
        assert entered.wait(timeout=1.0)
        t2 = threading.Thread(target=store.close)
        t2.start()
        time.sleep(0.05)
        assert t2.is_alive() and usage_closed == []
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert not t1.is_alive() and not t2.is_alive() and usage_closed == [True]
    finally:
        store.close()
