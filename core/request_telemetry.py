"""Универсальная телеметрия запросов моста с очередью, NDJSON-спулом и fanout."""
from __future__ import annotations
import atexit
import contextlib
import os
import queue
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any
import core.telemetry_backend as tb
from core.runtime_env import env_bool, flag_enabled
from core.session_index import SessionIndexWorker
from core.telemetry_backend import insert_rows_atomic, prune_bridge_requests
from core.telemetry_config import resolve_runtime_config
from core.telemetry_contracts import MetricsSnapshot, SegmentKey, SinkAdapterProtocol, SinkName, TelemetryBackendKind
from core.telemetry_fanout import TelemetryFanoutCoordinator
from core.telemetry_flow import build_architecture_flow
from core.telemetry_query import TelemetryReader
from core.telemetry_spool import SpoolIngester, resolve_spool_config
from core.telemetry_spool_ingest import SegmentBatch
from core.telemetry_sql import COLUMNS, NAMES, classify_caller, make_row, sanitize_scalar, scan_bound
from core.telemetry_util import as_float, as_int, close_quietly, first_truthy
__all__ = ["COLUMNS", "RequestTelemetryStore", "build_architecture_flow", "classify_caller", "sanitize_scalar"]
_FLAG, _BRIDGES_FLAG = "BRIDGE_TELEMETRY_ENABLED", "BRIDGE_TELEMETRY_BRIDGES"
_BACKEND_LOCK, _GATES = threading.RLock(), {
    None: lambda: flag_enabled(_FLAG), True: lambda: env_bool(os.environ, (_FLAG,), True), False: lambda: False}
try:
    import duckdb  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
except Exception:
    duckdb = None
class _UsageSink(SinkAdapterProtocol):
    @property
    def sink_name(self) -> SinkName:
        return SinkName.USAGE_JSONL
    def __init__(self, store: RequestTelemetryStore) -> None:
        self._store = store
    def write_batch(self, events: Sequence[Mapping[str, object]]) -> int:
        rows = [make_row(event, *self._store._limits) for event in events]
        self._store._write_usage_log(rows, NAMES)
        return len(rows)
    def recover_tail_keys(self, limit: int) -> frozenset[str]:
        return frozenset()
class RequestTelemetryStore(TelemetryReader):
    """Неблокирующая очередь + фоновый writer и fanout; БД защищена единым замком."""
    def __init__(self, db_path: str | None = None, *, force_sqlite: bool = False, autostart: bool = True, **cfg: Any) -> None:
        super().__init__(db_path, cfg)
        self._gate = _GATES.get(cfg.get("enabled"), _GATES[None])
        self._open_lock, self._flush_lock, self._stop = threading.Lock(), threading.Lock(), threading.Event()
        limit = as_int(self._c["max_field_len"])
        self._limits = (limit, scan_bound(limit, as_int(self._c["redact_scan_factor"]), as_int(self._c["redact_scan_min"])))
        self._last_prune, self._opened, self._fanout_offset = 0.0, False, 0
        self._thread, self._force_sqlite, self._autostart = None, force_sqlite, autostart
        self._backend, self._backend_status, self._usage_log = None, {}, None
        with contextlib.suppress(Exception):
            from core.usage_log import create_usage_log_writer  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
            self._usage_log = create_usage_log_writer(cfg)
        self._spool = SpoolIngester(resolve_spool_config(cfg, db_path=self.db_path), clock=cfg.get("spool_clock"))
        self._fanout, self._session_worker, self._rows_per_flush, self._spool_lag_bytes = None, None, 0.0, 0
        self._bridges_seen, self._was_enabled = False, False
        self._index_cfg = {key: cfg[key] for key in ("sessions_dir", "session_index_enabled", "session_index_db_path", "session_index_interval_s") if key in cfg}
        self._fanout_key = SegmentKey(f"memory-{id(self)}", "", time.time_ns(), 0, "memory", 0)
    @property
    def enabled(self) -> bool:
        return bool(self._gate())
    is_enabled = enabled.fget
    def _bump(self, name: str, amount: int = 1) -> None:
        with self._stat_lock:
            self._stats[name] += amount
    def ensure_open(self) -> bool:
        bridges = flag_enabled(_BRIDGES_FLAG)
        self._bridges_seen = self._bridges_seen or bridges
        active = self.enabled and (bridges or not self._bridges_seen)
        with self._open_lock:
            if active and (not self._opened or not self._was_enabled):
                self._open_once()
            elif not active and self._was_enabled:
                self._pause()
                self._was_enabled = False
            return bool(active and self._ready)
    def _open_once(self) -> None:
        if not self._opened:
            self._open_backend(self._force_sqlite)
        self._fanout = TelemetryFanoutCoordinator(
            self._spool.config.spool_dir, lambda events: self._persist_batch(self._rows(events), write_usage=False) or 0, _UsageSink(self))
        cfg = replace(resolve_runtime_config(), **self._index_cfg)
        self._session_worker = SessionIndexWorker(cfg, self._fanout.set_session_index_summary)
        if not self._opened and self._ready and self._autostart:
            self._thread = threading.Thread(target=self._writer_loop, name="bridge-telemetry-writer", daemon=True)
            self._thread.start()
            atexit.register(self.close)
        self._opened, self._was_enabled = True, True
    def _pause(self) -> None:
        for target in (self._fanout, self._session_worker):
            if target is not None:
                target.quiesce(1.0)
    def _guarded_flush(self, max_batches: int | None = None) -> None:
        try:
            self.flush(max_batches)
        except Exception:
            self._bump("dropped_events")
    def _open_backend(self, force_sqlite: bool) -> None:
        cfg = replace(resolve_runtime_config(), db_backend=TelemetryBackendKind.SQLITE) if force_sqlite else resolve_runtime_config()
        with self._db_lock, _BACKEND_LOCK:
            try:
                backend, self._backend_status = tb.open_with_duckdb(first_truthy(self.db_path, "telemetry.duckdb"), cfg, duckdb)
                self._con = backend.connection
                self.engine = "duckdb" if backend.status.effective is TelemetryBackendKind.DUCKDB else "sqlite3"
                self.db_path = backend.status.db_path
                self._split_store = not force_sqlite and self.engine == "sqlite3"
                self._backend, self._ready = backend, True
            except Exception:
                self._con, self._backend, self._ready = None, None, False
                self.engine, self._split_store = "disabled", False
        self._safe_prune()
    def record_request(self, event: Mapping[str, Any]) -> bool:
        if not self.ensure_open():
            return False
        try:
            self._queue.put_nowait(dict(event))
        except (queue.Full, TypeError, ValueError):
            self._bump("dropped_events")
            return False
        return True
    def _rows(self, events: Sequence[Mapping[str, Any]]) -> list[tuple]:
        rows: list[tuple] = []
        for event in events:
            try:
                rows.append(make_row(event, *self._limits))
            except (TypeError, ValueError):
                self._bump("dropped_events")
        return rows
    def _drain(self) -> list[tuple]:
        events: list[Mapping[str, Any]] = []
        for _ in range(as_int(self._c["batch_size"])):
            try:
                events.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return self._rows(events)
    def _insert(self, batch: list[tuple[Any, ...]]) -> None:
        if self._ready and self._backend is not None:
            insert_rows_atomic(self._backend, batch)
    def _persist_batch(self, batch: list[tuple[Any, ...]], *, write_usage: bool = True) -> int | None:
        if not batch:
            return 0
        try:
            with self._db_lock:
                if not self._ready or self._backend is None:
                    return None
                self._insert(batch)
            if write_usage:
                self._write_usage_log(batch)
            return len(batch)
        except Exception:
            return None
    def _store_batch(self, batch: list[tuple]) -> int:
        if self._fanout is not None and batch:
            events = tuple(dict(zip(NAMES, row)) for row in batch)
            start, end = self._fanout_offset, self._fanout_offset + len(batch)
            self._fanout_offset = end
            written = self._fanout.process_batch(SegmentBatch(self._fanout_key, events, start, end))
        else:
            written = self._persist_batch(batch)
        if not written:
            self._bump("dropped_events", len(batch))
            return 0
        return written
    def _write_usage_log(self, batch: Sequence[tuple], names: Sequence[str] | None = None) -> None:
        try:
            if self._usage_log is not None:
                self._usage_log.write_rows(batch, names or NAMES)
        except Exception:
            self._bump("usage_log_errors")
    def usage_log_status(self) -> dict[str, Any]:
        if self._usage_log is None:
            return {"enabled": False}
        with contextlib.suppress(Exception):
            return dict(self._usage_log.status_snapshot())
        return {"enabled": False}
    def spool_status(self) -> dict[str, Any]:
        return self._spool.status_snapshot()
    def is_db_healthy(self) -> bool:
        return self._ready and self._con is not None
    def _write_spool_events(self, events: Sequence[Mapping[str, Any]]) -> int | None:
        return self._persist_batch(self._rows(events))
    def _ingest_spool(self, max_batches: int | None = None) -> int:
        if not self._ready:
            return 0
        return self._spool.ingest_batches(self._write_spool_events, as_int(self._c["batch_size"]), max_batches,
                                          on_drop=lambda n: self._bump("dropped_events", n), is_db_healthy=self.is_db_healthy)
    def flush(self, max_batches: int | None = None) -> int:
        if not self.ensure_open():
            return 0
        with self._flush_lock:
            batches = iter(self._drain, []) if max_batches is None else (self._drain() for _ in range(max_batches))
            written = sum(self._store_batch(batch) for batch in batches)
            spooled = self._ingest_spool(max_batches)
            self._rows_per_flush = float(written + spooled)
            self._spool_lag_bytes = self._spool.status_snapshot().get("lag_bytes", 0)
            return written + spooled
    def runtime_snapshot(self) -> MetricsSnapshot:
        return replace(self._fanout.get_snapshot() if self._fanout is not None else MetricsSnapshot(),
                       rows_per_flush=self._rows_per_flush, spool_lag_bytes=self._spool_lag_bytes,
                       db_backend_configured=self._backend_status.get("configured", "auto"),
                       db_backend_effective=self._backend_status.get("effective", "sqlite"),
                       db_fallback_used=self._backend_status.get("fallback_used", False),
                       db_fallback_reason=self._backend_status.get("fallback_reason", ""))
    def prune(self) -> None:
        with self._db_lock:
            if self._ready and self._con is not None:
                prune_bridge_requests(self._con, as_float(self._c["retention_days"]), as_int(self._c["max_rows"]))
                self._last_prune = time.monotonic()
    def _safe_prune(self) -> None:
        try:
            self.prune()
        except Exception:
            self._bump("prune_errors")
            self._last_prune = time.monotonic() - as_float(self._c["prune_interval_s"]) + as_float(self._c["prune_retry_s"])
    def _prune_due(self) -> bool:
        return time.monotonic() - self._last_prune >= as_float(self._c["prune_interval_s"])
    def _tick(self) -> None:
        self._guarded_flush(max(1, as_int(self._c["flush_max_batches"])))
        if self._prune_due():
            self._safe_prune()
    def _join_writer(self) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
    def _writer_loop(self) -> None:
        while not self._stop.wait(max(0.01, as_float(self._c["flush_interval_ms"]) / 1000.0)):
            self._tick()
        self._guarded_flush()
    def _migrate_schema(self, con: Any, engine: str) -> None:
        tb.migrate_legacy_schema(con, engine)
    def close(self) -> None:
        self._stop.set()
        self._join_writer()
        self._guarded_flush()
        self._pause()
        for target, args in ((self._session_worker, (1.0,)), (self._usage_log, ())):
            if target is not None:
                with contextlib.suppress(Exception):
                    target.close(*args)
        self._session_worker, self._usage_log = None, None
        with self._db_lock:
            self._ready = False
            close_quietly(self._con)
            self._con, self._backend = None, None
