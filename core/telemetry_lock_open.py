"""Открытие БД телеметрии: временная блокировка DuckDB не превращается в постоянный SQLite-fallback."""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Any

import core.telemetry_backend as tb
from core.telemetry_config import resolve_runtime_config
from core.telemetry_contracts import TelemetryBackendKind
from core.telemetry_lifecycle import sanitize_backend_error
from core.telemetry_util import first_truthy


def open_backend(
    store: Any, force_sqlite: bool, duckdb_mod: Any, backend_lock: threading.RLock
) -> bool:
    """Открыть backend; вернуть False только при временной блокировке DuckDB (можно повторить)."""
    cfg = (
        replace(resolve_runtime_config(), db_backend=TelemetryBackendKind.SQLITE)
        if force_sqlite
        else resolve_runtime_config()
    )
    with store._db_lock, backend_lock:
        try:
            backend, status = tb.open_with_duckdb(
                first_truthy(store.db_path, "telemetry.duckdb"), cfg, duckdb_mod
            )
            store._con, store.db_path = backend.connection, backend.status.db_path
            store.engine = (
                "duckdb"
                if backend.status.effective is TelemetryBackendKind.DUCKDB
                else "sqlite3"
            )
            store._split_store, store._backend, store._ready = (
                not force_sqlite and store.engine == "sqlite3",
                backend,
                True,
            )
            store._backend_status, store._transient_lock = status, False
        except tb.BackendLockedError as exc:
            store._con, store._backend, store._ready = None, None, False
            store.engine, store._split_store, store._transient_lock = (
                "disabled",
                False,
                True,
            )
            store._backend_status = {
                "configured": cfg.db_backend.value,
                "effective": "disabled",
                "fallback_used": False,
                "fallback_reason": sanitize_backend_error(exc),
            }
            return False
        except Exception as exc:
            store._con, store._backend, store._ready = None, None, False
            store.engine, store._split_store, store._transient_lock = (
                "disabled",
                False,
                False,
            )
            store._backend_status = {
                "configured": cfg.db_backend.value,
                "effective": "disabled",
                "fallback_used": False,
                "fallback_reason": sanitize_backend_error(exc),
            }
    store._safe_prune()
    return True
