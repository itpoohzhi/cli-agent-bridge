"""Жизненный цикл воркеров телеметрии, флаг bridges и fail-honest адаптер usage_log."""
from __future__ import annotations
import contextlib
import os
import queue
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol, final
from core.runtime_env import DynamicFlagSource
from core.session_index import SessionIndexWorker
from core.telemetry_config import resolve_runtime_config
from core.telemetry_contracts import EventRecordLike, MetricsSnapshot, SinkAdapterProtocol, SinkName
from core.telemetry_fanout import TelemetryFanoutCoordinator
from core.telemetry_quality import redact_sensitive_text
from core.telemetry_sql import NAMES
from core.telemetry_util import close_quietly
__all__ = ("BRIDGES_FLAG_NAME", "DEFAULT_PAUSE_TIMEOUT_S", "PauseOutcome", "UsageSinkAdapter",
    "bridges_flag_enabled", "build_runtime_snapshot", "close_store_locked", "close_target_quietly",
    "create_usage_log_safe", "drain_queue_events", "is_stop_event_set", "open_store_workers",
    "open_telemetry_workers", "pause_telemetry_workers", "remaining_seconds", "sanitize_backend_error")
BRIDGES_FLAG_NAME, DEFAULT_PAUSE_TIMEOUT_S, _MAX_ERROR_REASON_LEN = "BRIDGE_TELEMETRY_BRIDGES", 1.0, 256
_INIT_ROLLBACK_QUIESCE_TIMEOUT_S = DEFAULT_PAUSE_TIMEOUT_S
_BRIDGES_SOURCE = DynamicFlagSource(BRIDGES_FLAG_NAME, default=True)
class _UsageStoreHost(Protocol):
    _usage_log: Any
    def _rows(self, events: Sequence[Mapping[str, Any]]) -> list[tuple[Any, ...]]: ...
    def _bump(self, name: str, amount: int = 1) -> None: ...
def bridges_flag_enabled() -> bool: return _BRIDGES_SOURCE.enabled(fallback=True)
def is_stop_event_set(stop: object) -> bool: return bool(fn()) if callable(fn := getattr(stop, "is_set", None)) else False
def remaining_seconds(deadline: float) -> float: return max(0.0, deadline - time.monotonic())
def sanitize_backend_error(exc: BaseException) -> str:
    compact = " ".join(redact_sensitive_text(f"{type(exc).__name__}: {exc}")[0].split())
    return compact[:_MAX_ERROR_REASON_LEN] if compact else "unknown backend error"
def create_usage_log_safe(cfg: Mapping[str, Any]) -> Any:
    with contextlib.suppress(Exception):
        from core.usage_log import create_usage_log_writer  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
        return create_usage_log_writer(cfg)
    return None
def close_target_quietly(target: Any, *args: Any) -> None:
    if target is not None:
        with contextlib.suppress(Exception):
            target.close(*args)
def drain_queue_events(q: queue.Queue[Mapping[str, Any]], batch_size: int) -> list[Mapping[str, Any]]:
    events: list[Mapping[str, Any]] = []
    with contextlib.suppress(queue.Empty):
        for _ in range(batch_size):
            events.append(q.get_nowait())
    return events
@dataclass(frozen=True, slots=True)
class PauseOutcome:
    ok: bool
    flush_lock_acquired: bool
    quiesced: bool
    worker_closed: bool
    error: str = ""
    def __bool__(self) -> bool: return self.ok
def open_telemetry_workers(
    spool_dir: str, db_writer: Callable[[Sequence[EventRecordLike]], int], usage_sink: SinkAdapterProtocol,
    index_cfg: Mapping[str, Any], *, on_fanout_created: Callable[[TelemetryFanoutCoordinator], None] | None = None,
) -> tuple[TelemetryFanoutCoordinator, SessionIndexWorker]:
    os.makedirs(spool_dir, mode=0o700, exist_ok=True)
    fanout = TelemetryFanoutCoordinator(spool_dir, db_writer, usage_sink)
    if on_fanout_created is not None:
        on_fanout_created(fanout)
    try:
        return fanout, SessionIndexWorker(replace(resolve_runtime_config(), **index_cfg), fanout.set_session_index_summary)
    except Exception as exc:
        quiesced = False
        with contextlib.suppress(Exception):
            quiesced = bool(fanout.quiesce(_INIT_ROLLBACK_QUIESCE_TIMEOUT_S))
        with contextlib.suppress(Exception):
            setattr(exc, "_fanout_rollback_quiesced", quiesced)
        raise
def open_store_workers(store: Any, db_writer: Callable[[Sequence[EventRecordLike]], int], usage_sink: SinkAdapterProtocol) -> None:
    try:
        store._fanout, store._session_worker = open_telemetry_workers(
            store._spool.config.spool_dir, db_writer, usage_sink, store._index_cfg, on_fanout_created=lambda f: setattr(store, "_fanout", f))
    except Exception as exc:
        if getattr(exc, "_fanout_rollback_quiesced", False):
            store._fanout = None
        raise
def build_runtime_snapshot(fanout: Any, rows_per_flush: float, spool_lag_bytes: int, status: Mapping[str, Any], default_effective: str) -> MetricsSnapshot:
    return replace(fanout.get_snapshot() if fanout is not None else MetricsSnapshot(), rows_per_flush=rows_per_flush,
        spool_lag_bytes=spool_lag_bytes, db_backend_configured=status.get("configured", "auto"),
        db_backend_effective=status.get("effective", default_effective),
        db_fallback_used=status.get("fallback_used", False), db_fallback_reason=status.get("fallback_reason", ""))
def _run_stop(target: Any, method: str, timeout_s: float, errors: list[str], *, check_thread: bool = False) -> bool:
    if target is None:
        return True
    try:
        res = getattr(target, method)(timeout_s)
        ok = True if res is None else bool(res)
    except Exception as exc:
        errors.append(f"{method}: {sanitize_backend_error(exc)}")
        return False
    if ok and check_thread and isinstance(t := getattr(target, "_thread", None), threading.Thread) and t.is_alive():
        errors.append(f"{method}: thread alive")
        return False
    if not ok:
        errors.append(f"{method}: returned False")
    return ok
def pause_telemetry_workers(fanout: Any, session_worker: Any, flush_lock: threading.Lock, timeout_s: float = DEFAULT_PAUSE_TIMEOUT_S) -> PauseOutcome:
    deadline, errors = time.monotonic() + max(0.0, float(timeout_s)), []
    quiesced = _run_stop(fanout, "quiesce", remaining_seconds(deadline), errors)
    worker_closed = _run_stop(session_worker, "close", remaining_seconds(deadline), errors, check_thread=True)
    acquired = flush_lock.acquire(timeout=remaining_seconds(deadline))
    if acquired:
        flush_lock.release()
    else:
        errors.append("flush_lock: timeout")
    return PauseOutcome(quiesced and worker_closed and acquired, acquired, quiesced, worker_closed, "; ".join(errors))
def close_store_locked(store: Any) -> None:
    store._closed, store._draining = True, False
    if not any((store._fanout is not None, store._session_worker is not None, store._usage_log is not None, store._con is not None, store._ready)):
        return
    outcome = store._pause_locked()
    if not (outcome.quiesced and outcome.flush_lock_acquired):
        return
    usage_log, store._usage_log = store._usage_log, None
    close_target_quietly(usage_log)
    with store._db_lock:
        store._ready = False
        close_quietly(store._con)
        store._con, store._backend = None, None
@final
class UsageSinkAdapter(SinkAdapterProtocol):
    """Fanout-адаптер usage_log: не глотает ошибки записи и делегирует tail-recovery."""
    def __init__(self, store: _UsageStoreHost) -> None: self._store = store
    @property
    def sink_name(self) -> SinkName: return SinkName.USAGE_JSONL
    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        usage_log = self._store._usage_log
        if usage_log is None or not events or not (rows := self._store._rows(events)):
            return 0
        try:
            written = usage_log.write_rows(rows, NAMES)
        except Exception:
            self._store._bump("usage_log_errors")
            raise
        return len(rows) if written is None else int(written)
    def recover_tail_keys(self, limit: int) -> frozenset[str]:
        recover = getattr(self._store._usage_log, "recover_tail_keys", None)
        if not callable(recover):
            return frozenset()
        keys: Any = recover(limit)
        return frozenset(k for k in keys if isinstance(k, str) and k)
