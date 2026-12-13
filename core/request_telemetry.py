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
from core.telemetry_backend import insert_rows_atomic, prune_bridge_requests
from core.telemetry_config import resolve_runtime_config
from core.telemetry_contracts import MetricsSnapshot, SegmentKey, TelemetryBackendKind
from core.telemetry_flow import build_architecture_flow
from core.telemetry_lifecycle import (PauseOutcome, UsageSinkAdapter as _UsageSink, bridges_flag_enabled,
    build_runtime_snapshot, close_target_quietly, create_usage_log_safe, drain_queue_events, is_stop_event_set,
    open_telemetry_workers, pause_telemetry_workers, sanitize_backend_error)
from core.telemetry_query import TelemetryReader
from core.telemetry_spool import SpoolIngester, resolve_spool_config
from core.telemetry_spool_ingest import SegmentBatch
from core.telemetry_sql import COLUMNS, NAMES, classify_caller, make_row, sanitize_scalar, scan_bound
from core.telemetry_util import as_float, as_int, close_quietly, first_truthy
__all__ = ["COLUMNS", "RequestTelemetryStore", "build_architecture_flow", "classify_caller", "sanitize_scalar"]
_FLAG = "BRIDGE_TELEMETRY_ENABLED"
_BACKEND_LOCK, _GATES = threading.RLock(), {
    None: lambda: flag_enabled(_FLAG), True: lambda: env_bool(os.environ, (_FLAG,), True), False: lambda: False}
try:
    import duckdb  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
except Exception:
    duckdb = None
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
        self._backend, self._backend_status = None, {}
        self._usage_log = create_usage_log_safe(cfg)
        self._spool = SpoolIngester(resolve_spool_config(cfg, db_path=self.db_path), clock=cfg.get("spool_clock"))
        self._fanout, self._session_worker, self._rows_per_flush, self._spool_lag_bytes = None, None, 0.0, 0
        self._was_enabled, self._closed, self._draining = False, False, False
        self._last_pause_outcome: PauseOutcome | None = None
        self._index_cfg = {k: cfg[k] for k in ("sessions_dir", "session_index_enabled", "session_index_db_path", "session_index_interval_s") if k in cfg}
        self._fanout_key = SegmentKey(f"memory-{id(self)}", "", time.time_ns(), 0, "memory", 0)
    @property
    def enabled(self) -> bool: return bool(self._gate())
    is_enabled = enabled.fget
    @property
    def last_pause_outcome(self) -> PauseOutcome | None: return self._last_pause_outcome
    def _bump(self, name: str, amount: int = 1) -> None:
        with self._stat_lock:
            self._stats[name] = self._stats.get(name, 0) + amount
    def _is_active(self) -> bool:
        return not self._closed and (self._draining or not is_stop_event_set(self._stop)) and self.enabled and bridges_flag_enabled()
    def _pause_pending(self) -> bool: return self._last_pause_outcome is not None and not self._last_pause_outcome.ok
    def _pause_locked(self, timeout_s: float = 1.0) -> PauseOutcome:
        outcome = pause_telemetry_workers(self._fanout, self._session_worker, self._flush_lock, timeout_s)
        self._last_pause_outcome = outcome
        if outcome.ok:
            self._fanout, self._session_worker, self._was_enabled = None, None, False
        else:
            self._bump("pause_errors")
        return outcome
    def ensure_open(self) -> bool:
        with self._open_lock:
            if self._pause_pending() and not self._pause_locked().ok:
                return False
            active = self._is_active()
            if active and (not self._opened or not self._was_enabled):
                self._open_once()
            elif not active and self._was_enabled:
                self._pause_locked()
            return bool(active and self._ready and self._was_enabled)
    def _open_once(self) -> None:
        if self._closed or is_stop_event_set(self._stop):
            return
        if not self._opened:
            self._open_backend(self._force_sqlite)
            self._opened = True
        if not self._ready or self._closed or is_stop_event_set(self._stop):
            return
        if self._fanout is None or self._session_worker is None:
            self._fanout, self._session_worker = open_telemetry_workers(
                self._spool.config.spool_dir, lambda ev: self._persist_batch(self._rows(ev), write_usage=False) or 0, _UsageSink(self), self._index_cfg)
        if self._thread is None and self._autostart:
            self._thread = threading.Thread(target=self._writer_loop, name="bridge-telemetry-writer", daemon=True)
            self._thread.start()
            atexit.register(self.close)
        self._was_enabled = True
    def _pause(self, timeout_s: float = 1.0) -> PauseOutcome:
        with self._open_lock:
            return self._pause_locked(timeout_s)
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
                self._con, self.db_path = backend.connection, backend.status.db_path
                self.engine = "duckdb" if backend.status.effective is TelemetryBackendKind.DUCKDB else "sqlite3"
                self._split_store, self._backend, self._ready = not force_sqlite and self.engine == "sqlite3", backend, True
            except Exception as exc:
                self._con, self._backend, self._ready, self.engine, self._split_store = None, None, False, "disabled", False
                self._backend_status = {"configured": cfg.db_backend.value, "effective": "disabled", "fallback_used": False, "fallback_reason": sanitize_backend_error(exc)}
        self._safe_prune()
    def record_request(self, event: Mapping[str, Any]) -> bool:
        if self._closed or is_stop_event_set(self._stop) or not self.ensure_open():
            return False
        try:
            self._queue.put_nowait(dict(event))
        except (queue.Full, TypeError, ValueError):
            self._bump("dropped_events")
            return False
        return True
    def _rows(self, events: Sequence[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
        rows: list[tuple[Any, ...]] = []
        for event in events:
            try:
                rows.append(make_row(event, *self._limits))
            except (TypeError, ValueError):
                self._bump("dropped_events")
        return rows
    def _drain(self) -> list[tuple[Any, ...]]: return self._rows(drain_queue_events(self._queue, as_int(self._c["batch_size"])))
    def _insert(self, batch: list[tuple[Any, ...]]) -> None:
        if self._ready and self._backend is not None:
            insert_rows_atomic(self._backend, batch)
    def _persist_batch(self, batch: list[tuple[Any, ...]], *, write_usage: bool = True) -> int | None:
        if not batch:
            return 0
        try:
            with self._db_lock:
                if not self._is_active() or not self._ready or self._backend is None:
                    return None
                self._insert(batch)
            if write_usage and self._is_active():
                self._write_usage_log(batch)
            return len(batch)
        except Exception:
            return None
    def _store_batch(self, batch: list[tuple[Any, ...]]) -> int:
        if not batch or not self._is_active() or not self._ready:
            return 0
        if (fanout := self._fanout) is not None:
            events = tuple(dict(zip(NAMES, row)) for row in batch)
            start, end = self._fanout_offset, self._fanout_offset + len(batch)
            self._fanout_offset = end
            written: int | None = fanout.process_batch(SegmentBatch(self._fanout_key, events, start, end))
        else:
            written = self._persist_batch(batch)
        if not written:
            self._bump("dropped_events", len(batch))
            return 0
        return written
    def _write_usage_log(self, batch: Sequence[tuple[Any, ...]], names: Sequence[str] | None = None) -> int:
        if self._usage_log is None or not batch:
            return 0
        try:
            written = self._usage_log.write_rows(batch, names or NAMES)
            return len(batch) if written is None else int(written)
        except Exception:
            self._bump("usage_log_errors")
            return 0
    def usage_log_status(self) -> dict[str, Any]:
        if self._usage_log is not None:
            with contextlib.suppress(Exception):
                return dict(self._usage_log.status_snapshot())
        return {"enabled": False}
    def spool_status(self) -> dict[str, Any]: return self._spool.status_snapshot()
    def is_db_healthy(self) -> bool: return self._is_active() and self._ready and self._con is not None
    def _write_spool_events(self, events: Sequence[Mapping[str, Any]]) -> int | None:
        return None if (not self._is_active() or not self._ready or self._fanout is None) else self._persist_batch(self._rows(events))
    def _ingest_spool(self, max_batches: int | None = None) -> int:
        if not self._is_active() or not self._ready:
            return 0
        return self._spool.ingest_batches(
            self._write_spool_events, as_int(self._c["batch_size"]), max_batches,
            on_drop=lambda n: self._bump("dropped_events", n), is_db_healthy=self.is_db_healthy)
    def _flush_once(self, max_batches: int | None = None) -> int:
        with self._flush_lock:
            if not self._is_active() or not self._ready:
                return 0
            written, remaining = 0, None if max_batches is None else max(0, max_batches)
            while self._is_active() and self._ready and (remaining is None or remaining > 0):
                if not (batch := self._drain()):
                    break
                written += self._store_batch(batch)
                if remaining is not None:
                    remaining -= 1
            spooled = self._ingest_spool(max_batches) if (self._is_active() and self._ready) else 0
            self._rows_per_flush = float(written + spooled)
            self._spool_lag_bytes = int((snap := self._spool.status_snapshot()).get("spool_lag_bytes", snap.get("lag_bytes", 0)))
            return written + spooled
    def flush(self, max_batches: int | None = None) -> int:
        return self._flush_once(max_batches) if self.ensure_open() else 0
    def runtime_snapshot(self) -> MetricsSnapshot:
        return build_runtime_snapshot(
            self._fanout, self._rows_per_flush, self._spool_lag_bytes,
            self._backend_status, "disabled" if not self._ready else self.engine)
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
    def _prune_due(self) -> bool: return time.monotonic() - self._last_prune >= as_float(self._c["prune_interval_s"])
    def _tick(self) -> None:
        self._guarded_flush(max(1, as_int(self._c["flush_max_batches"])))
        if self._prune_due():
            self._safe_prune()
    def _join_writer(self) -> None:
        if (thread := self._thread) is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
    def _writer_loop(self) -> None:
        while not self._stop.wait(max(0.01, as_float(self._c["flush_interval_ms"]) / 1000.0)):
            self._tick()
        self._guarded_flush()
    def _migrate_schema(self, con: Any, engine: str) -> None: tb.migrate_legacy_schema(con, engine)
    def close(self) -> None:
        self._draining = True
        self._stop.set()
        self._join_writer()
        if self._ready and not self._closed and self._is_active():
            self._guarded_flush()
        with self._open_lock:
            self._closed, self._draining = True, False
            if not self._pause_locked().ok:
                return
            usage_log, self._usage_log = self._usage_log, None
            close_target_quietly(usage_log)
            with self._db_lock:
                self._ready = False
                close_quietly(self._con)
                self._con, self._backend = None, None
