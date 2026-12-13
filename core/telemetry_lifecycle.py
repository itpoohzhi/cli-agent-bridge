"""Жизненный цикл воркеров телеметрии, флаг bridges и fail-honest адаптер usage_log."""
from __future__ import annotations
import contextlib
import os
import queue
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Protocol, final
from core.runtime_env import DynamicFlagSource
from core.session_index import SessionIndexWorker
from core.telemetry_config import resolve_runtime_config
from core.telemetry_contracts import EventRecordLike, MetricsSnapshot, SinkAdapterProtocol, SinkName
from core.telemetry_fanout import TelemetryFanoutCoordinator
from core.telemetry_quality import redact_sensitive_text
from core.telemetry_sql import NAMES

__all__ = (
    "BRIDGES_FLAG_NAME", "UsageSinkAdapter", "bridges_flag_enabled", "build_runtime_snapshot",
    "close_target_quietly", "create_usage_log_safe", "drain_queue_events", "is_stop_event_set",
    "open_telemetry_workers", "pause_telemetry_workers", "remaining_seconds", "sanitize_backend_error",
)
BRIDGES_FLAG_NAME = "BRIDGE_TELEMETRY_BRIDGES"
_BRIDGES_SOURCE = DynamicFlagSource(BRIDGES_FLAG_NAME, default=True)
_MAX_ERROR_REASON_LEN = 256


class _UsageStoreHost(Protocol):
    _usage_log: Any
    def _rows(self, events: Sequence[Mapping[str, Any]]) -> list[tuple[Any, ...]]: ...
    def _bump(self, name: str, amount: int = 1) -> None: ...


def bridges_flag_enabled() -> bool:
    """Kill-switch BRIDGE_TELEMETRY_BRIDGES (по умолчанию включён при отсутствии флага)."""
    return _BRIDGES_SOURCE.enabled(fallback=True)

def is_stop_event_set(stop: object) -> bool:
    """Безопасно проверяет threading.Event или тестовый stub без метода is_set."""
    is_set = getattr(stop, "is_set", None)
    return bool(is_set()) if callable(is_set) else False

def remaining_seconds(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())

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
    for _ in range(batch_size):
        try:
            events.append(q.get_nowait())
        except queue.Empty:
            break
    return events

def open_telemetry_workers(
    spool_dir: str, db_writer: Callable[[Sequence[EventRecordLike]], int],
    usage_sink: SinkAdapterProtocol, index_cfg: Mapping[str, Any],
) -> tuple[TelemetryFanoutCoordinator, SessionIndexWorker]:
    os.makedirs(spool_dir, mode=0o700, exist_ok=True)
    fanout = TelemetryFanoutCoordinator(spool_dir, db_writer, usage_sink)
    worker = SessionIndexWorker(replace(resolve_runtime_config(), **index_cfg), fanout.set_session_index_summary)
    return fanout, worker

def build_runtime_snapshot(
    fanout: Any, rows_per_flush: float, spool_lag_bytes: int, status: Mapping[str, Any], default_effective: str,
) -> MetricsSnapshot:
    base = fanout.get_snapshot() if fanout is not None else MetricsSnapshot()
    return replace(
        base, rows_per_flush=rows_per_flush, spool_lag_bytes=spool_lag_bytes,
        db_backend_configured=status.get("configured", "auto"),
        db_backend_effective=status.get("effective", default_effective),
        db_fallback_used=status.get("fallback_used", False),
        db_fallback_reason=status.get("fallback_reason", ""),
    )

def pause_telemetry_workers(
    fanout: Any, session_worker: Any, flush_lock: threading.Lock, timeout_s: float = 1.0,
) -> bool:
    """Останавливает fanout/session_worker и ждёт in-flight flush в рамках одного дедлайна."""
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    if fanout is not None:
        with contextlib.suppress(Exception):
            fanout.quiesce(remaining_seconds(deadline))
    close_target_quietly(session_worker, remaining_seconds(deadline))
    acquired = flush_lock.acquire(timeout=remaining_seconds(deadline))
    if acquired:
        flush_lock.release()
    return acquired


@final
class UsageSinkAdapter(SinkAdapterProtocol):
    """Fanout-адаптер usage_log: не глотает ошибки записи и делегирует tail-recovery."""
    def __init__(self, store: _UsageStoreHost) -> None: self._store = store
    @property
    def sink_name(self) -> SinkName: return SinkName.USAGE_JSONL
    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        usage_log = self._store._usage_log
        if usage_log is None or not events:
            return 0
        rows = self._store._rows(events)
        if not rows:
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
