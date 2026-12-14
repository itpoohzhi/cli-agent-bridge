"""БД-бэкенд телеметрии с выбором DuckDB/SQLite, атомарным дедупом и TTL-prune."""
from __future__ import annotations
import contextlib
import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Iterator, MutableMapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, final
from core.telemetry_config import TelemetryRuntimeConfig, resolve_runtime_config
from core.telemetry_contracts import EventIdentity, TelemetryBackendKind
from core.telemetry_quality import build_event_identity, redact_sensitive_text
from core.telemetry_dedup import prepare_cross_source
from core.telemetry_sql import INGESTED_HASHES_SCHEMA, INSERT_SQL, MIGRATION_COLUMNS, NAMES, SCHEMA, Quantile
from core.telemetry_util import close_quietly
from core.telemetry_lock_errors import BackendLockedError, maybe_raise_locked
__all__ = (
    "BackendLockedError", "BackendStatus", "BackendUnavailableError", "BatchInsertItem", "BatchInsertResult", "HashPruneResult",
    "TelemetryDbBackend", "insert_rows_atomic", "migrate_legacy_schema", "open_telemetry_backend", "prune_bridge_requests",
)
logger = logging.getLogger(__name__)
try:
    import duckdb  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
    _duckdb_import_error = ""
except Exception as _import_exc:
    duckdb = None
    _duckdb_import_error = f"{type(_import_exc).__name__}: {_import_exc}"
_MAX_REASON_LEN = 256
_SELECT_HASH_SQL = "SELECT payload_hash FROM telemetry_ingested_hashes WHERE source_id = ? AND event_id = ?"
_INSERT_HASH_SQL = "INSERT INTO telemetry_ingested_hashes (source_id, event_id, payload_hash, ingested_ts, segment_uid) VALUES (?, ?, ?, ?, ?)"
_DELETE_OVERFLOW_SQL = "DELETE FROM telemetry_ingested_hashes WHERE (source_id, event_id) IN (SELECT source_id, event_id FROM telemetry_ingested_hashes ORDER BY ingested_ts ASC, source_id ASC, event_id ASC LIMIT ?)"
_DELETE_OVERFLOW_BEFORE_SQL = "DELETE FROM telemetry_ingested_hashes WHERE (source_id, event_id) IN (SELECT source_id, event_id FROM telemetry_ingested_hashes WHERE ingested_ts < ? ORDER BY ingested_ts ASC, source_id ASC, event_id ASC LIMIT ?)"
_DELETE_REQ_OVERFLOW_SQL = "DELETE FROM bridge_requests WHERE rowid IN (SELECT rowid FROM bridge_requests ORDER BY ts_epoch ASC NULLS FIRST, rowid ASC LIMIT ?)"
_COUNT_HASHES_SQL = "SELECT COUNT(*) FROM telemetry_ingested_hashes"
class BackendUnavailableError(RuntimeError):
    """Выбранный БД-бэкенд недоступен, а silent fallback запрещён."""
@final
@dataclass(frozen=True, slots=True)
class BackendStatus:
    """Наблюдаемый статус БД-бэкенда и redacted причина fallback (REQ-02)."""
    configured: TelemetryBackendKind
    effective: TelemetryBackendKind
    fallback_used: bool = False
    fallback_reason: str = ""
    db_path: str = ""
@final
@dataclass(frozen=True, slots=True)
class BatchInsertItem:
    """Элемент атомарной вставки с идентичностью, строкой и segment_uid."""
    identity: EventIdentity
    row: tuple[object, ...]
    segment_uid: str = ""
@final
@dataclass(frozen=True, slots=True)
class BatchInsertResult:
    """Итог атомарной вставки пачки с дедупом и фиксацией конфликтов."""
    inserted: int = 0
    duplicates: int = 0
    conflicts: int = 0
    conflict_keys: tuple[tuple[str, str], ...] = ()
@final
@dataclass(frozen=True, slots=True)
class HashPruneResult:
    """Итог безопасного TTL/size prune таблицы telemetry_ingested_hashes (G-2-01)."""
    deleted_ttl: int = 0
    deleted_overflow: int = 0
    remaining: int = 0
def _sanitize_reason(raw: str) -> str:
    compact = " ".join(redact_sensitive_text(raw)[0].split())
    return compact[:_MAX_REASON_LEN] if compact else "unknown backend error"
def migrate_legacy_schema(con: Any, kind: TelemetryBackendKind | str) -> None:
    if kind in (TelemetryBackendKind.DUCKDB, "duckdb"):
        for name, typ in MIGRATION_COLUMNS:
            con.execute(f"ALTER TABLE bridge_requests ADD COLUMN IF NOT EXISTS {name} {typ}")
        return
    present = {row[1] for row in con.execute("PRAGMA table_info(bridge_requests)").fetchall()}
    for name, typ in MIGRATION_COLUMNS:
        if name not in present:
            con.execute(f"ALTER TABLE bridge_requests ADD COLUMN {name} {typ}")
def _open_engine(kind: TelemetryBackendKind, base: str) -> tuple[Any, str]:
    if kind is TelemetryBackendKind.SQLITE:
        root, ext = os.path.splitext(base)
        path = base if base == ":memory:" else (f"{root}.sqlite3" if ext.lower() in ("", ".duckdb") else base)
    else:
        connect: Any = getattr(duckdb, "connect", None)
        if not callable(connect):
            raise BackendUnavailableError(_sanitize_reason(_duckdb_import_error or "duckdb package unavailable"))
        path = base
    if path != ":memory:":
        folder = os.path.dirname(path) or "."
        created = not os.path.isdir(folder)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        if created:
            os.chmod(folder, 0o700)
    con: Any = sqlite3.connect(path, check_same_thread=False, isolation_level=None) if kind is TelemetryBackendKind.SQLITE else getattr(duckdb, "connect")(path)
    try:
        if kind is TelemetryBackendKind.SQLITE:
            con.create_aggregate("quantile_cont", 2, Quantile)
        con.execute(f"CREATE TABLE IF NOT EXISTS bridge_requests ({SCHEMA})")
        con.execute(INGESTED_HASHES_SCHEMA)
        con.execute("CREATE INDEX IF NOT EXISTS idx_ingested_hashes_ts ON telemetry_ingested_hashes (ingested_ts)")
        if kind is TelemetryBackendKind.SQLITE:
            con.execute("CREATE INDEX IF NOT EXISTS idx_bridge_requests_ts ON bridge_requests (ts_epoch)")
        migrate_legacy_schema(con, kind)
        if path != ":memory:" and os.path.exists(path):
            os.chmod(path, 0o600)
    except Exception:
        close_quietly(con)
        raise
    return con, path
def _count(con: Any, sql: str) -> int:
    row = con.execute(sql).fetchone()
    return int(row[0]) if row is not None else 0
def _ttl_cutoff(ttl_cutoff_epoch: float, min_unacked: float | None) -> float | None:
    if not math.isfinite(ttl_cutoff_epoch):
        return None
    return ttl_cutoff_epoch if min_unacked is None else (min(ttl_cutoff_epoch, min_unacked) if math.isfinite(min_unacked) else None)
class TelemetryDbBackend:
    """Управляемое соединение БД телеметрии с атомарным дедупом и безопасным prune."""
    def __init__(self, con: Any, status: BackendStatus, config: TelemetryRuntimeConfig) -> None:
        self._con: Any = con
        self._status, self._config, self._lock = status, config, threading.Lock()
    @property
    def status(self) -> BackendStatus:
        return self._status
    @property
    def connection(self) -> Any:
        return self._con
    def __enter__(self) -> TelemetryDbBackend:
        return self
    def __exit__(self, *_exc: object) -> None:
        self.close()
    def close(self) -> None:
        with self._lock:
            close_quietly(self._con)
            self._con = None
    @contextlib.contextmanager
    def _tx(self) -> Iterator[Any]:
        with self._lock:
            if self._con is None:
                raise BackendUnavailableError("telemetry backend is closed")
            con = self._con
            con.execute("BEGIN")
            try:
                yield con
                con.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(Exception):
                    con.execute("ROLLBACK")
                raise
    def _plan_batch(
        self, con: Any, items: Sequence[BatchInsertItem], now_ts: float
    ) -> tuple[list[tuple[str, str, str, float, str]], list[tuple[object, ...]], int, list[tuple[str, str]]]:
        known: MutableMapping[tuple[str, str], str] = {}
        hash_rows: list[tuple[str, str, str, float, str]] = []
        req_rows: list[tuple[object, ...]] = []
        items, cross_duplicates = prepare_cross_source(con, items)
        conflicts, duplicates = list[tuple[str, str]](), cross_duplicates
        for item in items:
            key = (item.identity.source_id, item.identity.event_id)
            if key not in known:
                row = con.execute(_SELECT_HASH_SQL, [key[0], key[1]]).fetchone()
                if row is not None:
                    known[key] = str(row[0])
            existing = known.get(key)
            if existing is None:
                known[key] = item.identity.payload_hash
                hash_rows.append((key[0], key[1], item.identity.payload_hash, now_ts, item.segment_uid))
                req_rows.append(item.row)
            elif existing == item.identity.payload_hash:
                duplicates += 1
            else:
                conflicts.append(key)
                logger.warning("Telemetry payload_hash conflict for %s", _sanitize_reason(f"{key[0]}/{key[1]}"))
        return hash_rows, req_rows, duplicates, conflicts
    def insert_batch_atomic(self, items: Sequence[BatchInsertItem], ingested_ts: float | None = None) -> BatchInsertResult:
        """Атомарно вставляет новые хэши и строки bridge_requests в одной транзакции (CLM-04)."""
        if not items:
            return BatchInsertResult()
        now_ts = ingested_ts if (ingested_ts is not None and math.isfinite(ingested_ts) and ingested_ts > 0.0) else time.time()
        with self._tx() as con:
            hash_rows, req_rows, duplicates, conflicts = self._plan_batch(con, items, now_ts)
            if hash_rows:
                con.executemany(_INSERT_HASH_SQL, hash_rows)
                con.executemany(INSERT_SQL, req_rows)
        return BatchInsertResult(len(req_rows), duplicates, len(conflicts), tuple(conflicts))
    def prune_ingested_hashes(
        self, *, ttl_cutoff_epoch: float, min_unacked_created_epoch: float | None = None, max_rows: int | None = None
    ) -> HashPruneResult:
        """Безопасный TTL/size prune: записи >= watermark защищены (fail-closed для replay)."""
        wm = min_unacked_created_epoch
        cutoff, cap = _ttl_cutoff(ttl_cutoff_epoch, wm), (self._config.hash_retention_max_rows if max_rows is None else max(0, max_rows))
        with self._tx() as con:
            before = _count(con, _COUNT_HASHES_SQL)
            if cutoff is not None:
                con.execute("DELETE FROM telemetry_ingested_hashes WHERE ingested_ts < ?", [cutoff])
            after_ttl = remaining = _count(con, _COUNT_HASHES_SQL)
            if after_ttl > cap and (wm is None or math.isfinite(wm)):
                sql, params = (_DELETE_OVERFLOW_SQL, [after_ttl - cap]) if wm is None else (_DELETE_OVERFLOW_BEFORE_SQL, [wm, after_ttl - cap])
                con.execute(sql, params)
                remaining = _count(con, _COUNT_HASHES_SQL)
        if remaining > cap and wm is not None and math.isfinite(wm):
            logger.warning("Protected unacked telemetry hashes (%d) exceed max_rows cap (%d)", remaining, cap)
        return HashPruneResult(max(0, before - after_ttl), max(0, after_ttl - remaining), remaining)
    def count_rows(self) -> tuple[int, int]:
        """Возвращает число строк bridge_requests и число записей telemetry_ingested_hashes."""
        with self._lock:
            if self._con is None:
                raise BackendUnavailableError("telemetry backend is closed")
            return _count(self._con, "SELECT COUNT(*) FROM bridge_requests"), _count(self._con, _COUNT_HASHES_SQL)
def open_telemetry_backend(db_path: str, config: TelemetryRuntimeConfig | None = None) -> TelemetryDbBackend:
    """Открывает БД телеметрии согласно TelemetryRuntimeConfig.db_backend (auto/duckdb/sqlite)."""
    cfg = resolve_runtime_config() if config is None else config
    if cfg.backend_config_warning:
        logger.warning("%s", _sanitize_reason(cfg.backend_config_warning))
    base = db_path if db_path == ":memory:" else os.path.expanduser(db_path)
    if cfg.db_backend is TelemetryBackendKind.SQLITE:
        con, path = _open_engine(TelemetryBackendKind.SQLITE, base)
        return TelemetryDbBackend(con, BackendStatus(TelemetryBackendKind.SQLITE, TelemetryBackendKind.SQLITE, db_path=path), cfg)
    try:
        con, path = _open_engine(TelemetryBackendKind.DUCKDB, base)
    except Exception as exc:
        reason = _sanitize_reason(str(exc) if isinstance(exc, BackendUnavailableError) else f"{type(exc).__name__}: {exc}")
        maybe_raise_locked(exc, reason)
        if cfg.db_backend is TelemetryBackendKind.DUCKDB:
            logger.error("Telemetry DB backend duckdb unavailable (fallback disabled): %s", reason)
            raise BackendUnavailableError(reason) from exc
        logger.warning("Telemetry DB backend fallback duckdb -> sqlite: %s", reason)
        con, path = _open_engine(TelemetryBackendKind.SQLITE, base)
        return TelemetryDbBackend(con, BackendStatus(TelemetryBackendKind.AUTO, TelemetryBackendKind.SQLITE, True, reason, path), cfg)
    return TelemetryDbBackend(con, BackendStatus(cfg.db_backend, TelemetryBackendKind.DUCKDB, db_path=path), cfg)
def open_with_duckdb(base: str, cfg: TelemetryRuntimeConfig, duckdb_mod: Any) -> tuple[TelemetryDbBackend, dict[str, Any]]:
    global duckdb
    previous = duckdb
    duckdb = duckdb_mod
    try:
        backend = open_telemetry_backend(base, cfg)
    finally:
        duckdb = previous
    s = backend.status
    return backend, {"configured": s.configured.value, "effective": s.effective.value, "fallback_used": s.fallback_used, "fallback_reason": s.fallback_reason}
def insert_rows_atomic(backend: TelemetryDbBackend, rows: Sequence[tuple[object, ...]]) -> BatchInsertResult:
    """Конвертирует 45-колоночные кортежи и атомарно вставляет их в БД."""
    if not rows:
        return BatchInsertResult()
    items: list[BatchInsertItem] = []
    for row in rows:
        pairs = tuple((name, "" if val is None else str(val)) for name, val in zip(NAMES, row, strict=False))
        fields = dict(pairs)
        source_id, event_id = fields.get("bridge_source") or "bridge", fields.get("event_id") or fields.get("request_id") or ""
        ident = build_event_identity(source_id, event_id, pairs)
        items.append(BatchInsertItem(identity=ident if event_id else replace(ident, event_id=ident.payload_hash), row=row))
    return backend.insert_batch_atomic(items)
def prune_bridge_requests(con: Any, retention_days: float, max_rows: int) -> None:
    """Удаляет устаревшие строки bridge_requests по TTL и точному избытку свыше max_rows."""
    con.execute("DELETE FROM bridge_requests WHERE ts_epoch < ?", [time.time() - float(retention_days) * 86400.0])
    excess = _count(con, "SELECT COUNT(*) FROM bridge_requests") - max(0, int(max_rows))
    if excess > 0:
        con.execute(_DELETE_REQ_OVERFLOW_SQL, [excess])
