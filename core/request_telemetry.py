"""Универсальная телеметрия запросов моста: DuckDB (fallback sqlite3), неблокирующая очередь и NDJSON-спул."""

from __future__ import annotations

import atexit
import contextlib
import itertools
import logging
import os
import queue
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any

from core import defaults as D
from core.runtime_env import env_bool, flag_enabled
from core.telemetry_flow import build_architecture_flow
from core.telemetry_query import TelemetryReader
from core.telemetry_spool import SpoolIngester, resolve_spool_config
from core.telemetry_spool_ingest import SinkDeliveryPending
from core.telemetry_sql import (
    COLUMNS,
    INSERT_SQL,
    MIGRATION_COLUMNS,
    NAMES,
    SCHEMA,
    ensure_quantile_sqlite,
    classify_caller,
    make_row,
    sanitize_scalar,
    scan_bound,
)
from core.telemetry_util import as_float, as_int, close_quietly, first_truthy

__all__ = [
    "COLUMNS",
    "RequestTelemetryStore",
    "build_architecture_flow",
    "classify_caller",
    "sanitize_scalar",
    "sinks_from_env",
    "db_backend_force_sqlite",
]

_KNOWN_SINKS = frozenset({"duckdb", "usage_jsonl", "cli_usage_jsonl"})
log = logging.getLogger("bridge.telemetry")

_DATA_ERROR_MARKERS = ("Constraint", "Conversion", "InvalidInput", "Binder", "TypeMismatch")


def _is_data_error(exc: BaseException) -> bool:
    """Отличить ядовитую строку (данные) от транзиентного отказа БД: только данные идут в poison-quarantine."""
    if isinstance(exc, (ValueError, UnicodeError, sqlite3.IntegrityError)):
        return True
    return any(marker in type(exc).__name__ for marker in _DATA_ERROR_MARKERS)


def sinks_from_env() -> list[str]:
    """BRIDGE_TELEMETRY_SINKS -> post-spool sink-список (DoD-1). Ключ НЕ задан -> дефолт [usage_jsonl,duckdb]; ключ есть, пусто -> явный пустой список (spool вне списка и всегда). Пустой элемент не отключает spool."""
    import os as _os

    if "BRIDGE_TELEMETRY_SINKS" not in _os.environ:
        from core import defaults as _D

        return list(_D.BRIDGE_TELEMETRY_SINKS)
    raw = _os.environ.get("BRIDGE_TELEMETRY_SINKS", "")
    if raw.strip() == "":
        return []
    _parsed = [s.strip().lower() for s in raw.split(",") if s.strip()]
    _unknown = [s for s in _parsed if s not in _KNOWN_SINKS]
    if _unknown:
        log.warning("BRIDGE_TELEMETRY_SINKS: неизвестные sink-и отброшены: %s", _unknown)
    return [s for s in _parsed if s in _KNOWN_SINKS]


def db_backend_force_sqlite() -> bool:
    """BRIDGE_TELEMETRY_DB_BACKEND=sqlite → force_sqlite (явный выбор; duckdb первичен, DoD-2)."""
    import os as _os

    return _os.environ.get("BRIDGE_TELEMETRY_DB_BACKEND", "duckdb").lower() == "sqlite"


try:  # DuckDB опционален: без него тот же SQL исполняется на stdlib sqlite3.
    import duckdb  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
except Exception:  # noqa: BLE001 - любой сбой импорта = fallback
    duckdb = None

_FLAG = "BRIDGE_TELEMETRY_ENABLED"
_GATES = {  # enabled из конструктора -> проверка «включено ли сейчас»; чужие значения = динамический флаг
    None: lambda: flag_enabled(_FLAG),
    True: lambda: env_bool(os.environ, (_FLAG,), True),
    False: lambda: False,
}
_INDEX_SQL: dict[str, tuple[str, ...]] = {
    "sqlite3": (
        "CREATE INDEX IF NOT EXISTS idx_bridge_requests_ts ON bridge_requests (ts_epoch)",
    ),
}


def _sqlite(base: str) -> tuple[Any, str, str]:
    """sqlite3-фолбэк на отдельном файле .sqlite3 (файл .duckdb в sqlite никогда не передаётся)."""
    path = os.path.splitext(base)[0] + ".sqlite3"
    con: Any = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    ensure_quantile_sqlite(con)
    return con, "sqlite3", path


class RequestTelemetryStore(TelemetryReader):
    """Неблокирующая очередь + один фоновый writer; все операции с БД — под одним замком."""

    def __init__(
        self,
        db_path: str | None = None,
        *,
        force_sqlite: bool = False,
        autostart: bool = True,
        **cfg: Any,
    ) -> None:
        super().__init__(db_path, cfg)
        self._gate = _GATES.get(cfg.get("enabled"), _GATES[None])
        self._open_lock, self._stop = threading.Lock(), threading.Event()
        limit = as_int(self._c["max_field_len"])
        self._limits = (
            limit,
            scan_bound(
                limit,
                as_int(self._c["redact_scan_factor"]),
                as_int(self._c["redact_scan_min"]),
            ),
        )
        self._last_prune, self._opened = 0.0, False
        self._thread: threading.Thread | None = None
        self._force_sqlite, self._autostart = force_sqlite, autostart
        self._usage_log = self._init_usage_log(cfg)
        self._sinks = (
            list(cfg["sinks"]) if cfg.get("sinks") is not None else sinks_from_env()
        )
        self._engine_reason: str = "open:pending"
        self._gauges: dict[str, float] = {"rows_per_flush": 0.0, "spool_lag_bytes": 0.0}
        # ACK по пачкам: какие sink-и уже сохранили пачку (F-001, повторная доставка).
        self._sink_acks: dict[str, set[str]] = {}
        self._last_store_ok = False
        self._store_failure_is_data = False
        self._cli_init_failed = False
        self._cli_usage_log = self._init_cli_usage_log(cfg)
        self._spool = SpoolIngester(
            resolve_spool_config(cfg, db_path=self.db_path),
            clock=cfg.get("spool_clock"),
        )

    def _init_usage_log(self, cfg: Mapping[str, Any]) -> Any:
        try:
            from core.usage_log import create_usage_log_writer  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]

            return create_usage_log_writer(cfg)
        except Exception:  # noqa: BLE001 - лог опционален и не должен ронять стор
            return None

    @property
    def enabled(self) -> bool:
        return bool(self._gate())

    is_enabled = enabled.fget

    def _bump(self, name: str, amount: int = 1) -> None:
        with self._stat_lock:
            self._stats[name] = self._stats.get(name, 0) + amount

    def ensure_open(self) -> bool:
        enabled = self.enabled
        if all((enabled, not self._opened)):
            self._open_once()
        return all((enabled, self._ready))

    def _open_once(self) -> None:
        with self._open_lock:
            if not self._opened:
                if not self.enabled:
                    return  # выключенный master-флаг: стор не открывается (fail-open, ничего не пишем)
                self._open(self._force_sqlite)
                self._start_writer()
                self._opened = True

    def _start_writer(self) -> None:
        if all((self._ready, self._autostart)):
            self._thread = threading.Thread(
                target=self._writer_loop, name="bridge-telemetry-writer", daemon=True
            )
            self._thread.start()
            atexit.register(self.close)

    def _connect(self, base: str, force_sqlite: bool) -> tuple[Any, str, str, str]:
        """Соединение DuckDB либо sqlite3-фолбэк (отдельный файл) с агрегатом quantile_cont. Возвращает (con, engine, path, reason)."""
        force = force_sqlite or db_backend_force_sqlite()
        if force:
            con, engine, path = _sqlite(base)
            return con, engine, path, "backend_force_sqlite"
        connect: Any = getattr(duckdb, "connect", None)
        try:
            con: Any = connect(base)
            return con, "duckdb", base, "duckdb_primary"
        except Exception as exc:  # noqa: BLE001 - занятый/повреждённый файл/lock -> sqlite3; причина в логе _open (DoD-2)
            reason = f"duckdb_unavailable:{type(exc).__name__}:{str(exc)[:160]}"
            con, engine, path = _sqlite(base)
            return con, engine, path, reason

    def _migrate_schema(self, con: Any, engine: str) -> None:
        """Идемпотентно добавить миграционные колонки в конец legacy-таблицы до схемы SCHEMA в обоих движках."""
        if engine == "duckdb":
            for name, typ in MIGRATION_COLUMNS:
                con.execute(
                    f"ALTER TABLE bridge_requests ADD COLUMN IF NOT EXISTS {name} {typ}"
                )
            return
        present = self._sqlite_columns(con)
        for name, typ in MIGRATION_COLUMNS:
            if name not in present:
                try:
                    con.execute(f"ALTER TABLE bridge_requests ADD COLUMN {name} {typ}")
                except sqlite3.OperationalError:
                    if name in self._sqlite_columns(con):
                        continue  # колонку успел добавить параллельный мигрант
                    raise  # блокировка/иная ошибка: неполную схему за успех не выдаём (F-001)

    @staticmethod
    def _sqlite_columns(con: Any) -> set[str]:
        """Фактический набор колонок legacy-таблицы (перепроверка после ошибки миграции)."""
        return {
            row[1]
            for row in con.execute("PRAGMA table_info(bridge_requests)").fetchall()
        }

    def _open(self, force_sqlite: bool) -> None:
        """Открыть стор (DuckDB либо sqlite3) и идемпотентно мигрировать схему; сбой не роняет мост."""
        if not self.enabled:
            return  # master-флаг OFF: стор не открывается (fail-open; ничего не пишется и не создаётся)
        base = os.path.expanduser(self.db_path)
        folder = first_truthy(os.path.dirname(base), ".")
        created = not os.path.isdir(folder)
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            if created:
                os.chmod(folder, 0o700)
            con, self.engine, self.db_path, self._engine_reason = self._connect(
                base, force_sqlite
            )
            self._split_store = self.engine == "sqlite3"
            con.execute(f"CREATE TABLE IF NOT EXISTS bridge_requests ({SCHEMA})")
            self._migrate_schema(con, self.engine)
            for statement in _INDEX_SQL.get(self.engine, ()):
                con.execute(statement)
            os.chmod(self.db_path, 0o600)
            self._con, self._ready = con, True
            log.info(
                "telemetry engine=%s path=%s reason=%s sinks=%s",
                self.engine,
                self.db_path,
                self._engine_reason,
                self._sinks,
            )
        except Exception:  # noqa: BLE001 - телеметрия не должна ронять мост
            self._con, self._ready, self.engine, self._split_store = (
                None,
                False,
                "disabled",
                False,
            )
            self._engine_reason = "open_failed: store disabled (fail-open)"
        self._safe_prune()

    def record_request(self, event: Mapping[str, Any]) -> bool:
        """Горячий путь O(1): без regex, чтения окружения по полям и I/O; False — выключено, очередь полна, мусор."""
        return self._enqueue(event) if self.ensure_open() else False

    def _enqueue(self, event: Mapping[str, Any]) -> bool:
        try:
            self._queue.put_nowait(dict(event))
        except (queue.Full, TypeError, ValueError):
            self._bump("dropped_events")
            return False
        return True

    def _rows(self, events: Sequence[Mapping[str, Any]]) -> list[tuple]:
        """Сырые события -> строки (редакция секретов здесь, в writer); негодное событие учитывается как отброшенное."""
        rows: list[tuple] = []
        for event in events:
            try:
                rows.append(make_row(event, *self._limits))
            except (TypeError, ValueError):
                self._bump("dropped_events")
        return rows

    def _drain(self) -> list[tuple]:
        """Снять до batch_size событий из очереди без ожидания и превратить их в строки."""
        events: list[Mapping[str, Any]] = []
        for _ in range(as_int(self._c["batch_size"])):
            try:
                events.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return self._rows(events)

    def _insert(self, batch: list[tuple]) -> None:
        con = self._con
        con.execute("BEGIN")
        try:
            con.executemany(INSERT_SQL, batch)
            con.execute("COMMIT")
        except BaseException:
            self._rollback(con)
            raise

    def _rollback(self, con: Any) -> None:
        try:
            con.execute("ROLLBACK")
        except Exception:  # noqa: BLE001 - откат не должен маскировать исходную ошибку записи
            self._bump("rollback_errors")

    def _persist_batch(self, batch: list[tuple]) -> int | None:
        """Sink-маршрут по BRIDGE_TELEMETRY_SINKS (DoD-1): duckdb/usage_jsonl/cli_usage_jsonl включены по списку; отказ sink-а не теряет строку из других sink-ов (fail-open). Повторная доставка той же пачки пропускает sink-и с уже сохранённым ACK по ключу пачки (F-001), пустой список sink-ов — no-op ACK (F-012)."""
        _effective = [str(s).lower() for s in self._sinks if str(s).lower() in _KNOWN_SINKS]
        self._sinks = _effective
        if not _effective:
            self._gauges["rows_per_flush"] = float(len(batch))
            return len(batch)
        memo: dict[str, set[str]] = getattr(self, "_sink_acks", None) or {}
        self._sink_acks = memo
        try:
            import hashlib as _hashlib

            _key = _hashlib.sha256(repr(batch).encode("utf-8", "surrogatepass")).hexdigest()
        except (ValueError, IndexError, KeyError, TypeError):
            _key = ""
        _acked = memo.get(_key, set()) if _key else set()
        delivered: dict[str, bool] = {}
        if "duckdb" in self._sinks and "duckdb" not in _acked:
            try:
                with self._db_lock:
                    self._insert(batch)
                delivered["duckdb"] = True
            except Exception as exc:  # noqa: BLE001 - продолжить остальные sink-и
                self._bump("store_errors")
                delivered["duckdb"] = False
                self._store_failure_is_data = _is_data_error(exc)
        if "usage_jsonl" in self._sinks and "usage_jsonl" not in _acked:
            delivered["usage_jsonl"] = self._write_usage_log(batch)
        if "cli_usage_jsonl" in self._sinks and "cli_usage_jsonl" not in _acked:
            delivered["cli_usage_jsonl"] = self._write_cli_usage_log(batch)
        for _name, _ok in delivered.items():
            if _ok:
                _acked.add(_name)
        self._gauges["rows_per_flush"] = float(len(batch))
        _all = set(_effective) <= _acked
        if _all:
            if _key:
                memo.pop(_key, None)
            return len(batch)
        if _key and _acked:
            while len(memo) >= 1024:
                memo.pop(next(iter(memo)))
            memo[_key] = set(_acked)
        return None

    def _store_batch(self, batch: list[tuple]) -> int:
        """Пачка очереди: учесть неполную доставку; спул подтверждается отдельно."""
        if (written := self._persist_batch(batch)) is not None:
            return written
        self._bump("dropped_events", len(batch))
        return 0

    def _write_cli_usage_log(self, batch: list[tuple]) -> bool:
        """Подтвердить только полную запись пачки; исключение или короткая запись требуют retry."""
        try:
            writer = self._cli_usage_log
            if writer is None and getattr(self, "_cli_init_failed", False):
                self._cli_usage_log = self._init_cli_usage_log(self._c)
                writer = self._cli_usage_log
                if writer is None:
                    self._bump("cli_usage_log_errors")
                    return False
            if writer is None:  # sink не сконфигурирован/штатно выключен — ACK без ошибки
                return True
            if not writer.is_enabled():
                return True
            if writer.write_rows(batch, NAMES) == len(batch):
                return True
        except Exception:  # noqa: BLE001 - продолжить другие sink-и
            self._bump("cli_usage_log_errors")
            return False
        self._bump("cli_usage_log_errors")
        return False

    def _init_cli_usage_log(self, cfg: Mapping[str, Any]) -> Any:
        """Ротационный cli-usage лог; включается только когда 'cli_usage_jsonl' в sink-списке и kill-switch не снят (fail-open)."""
        try:
            if "cli_usage_jsonl" not in self._sinks:
                return None
            from core.runtime_env import env_bool

            if not env_bool(os.environ, ("BRIDGE_CLI_USAGE_LOG_ENABLED",), False):
                return None
            from core.usage_log import RotatingUsageLogWriter, UsageLogConfig

            cli_cfg = UsageLogConfig(
                path=os.path.expanduser(
                    cfg.get("cli_usage_log_path", "~/.dsh/telemetry/cli-usage.jsonl")
                ),
                max_bytes=as_int(
                    self._c.get("usage_log_max_bytes", D.BRIDGE_USAGE_LOG_MAX_BYTES)
                ),
                backup_count=as_int(
                    self._c.get(
                        "usage_log_backup_count", D.BRIDGE_USAGE_LOG_BACKUP_COUNT
                    )
                ),
                retention_days=as_int(
                    self._c.get(
                        "usage_log_retention_days", D.BRIDGE_USAGE_LOG_RETENTION_DAYS
                    )
                ),
                rotate_daily=bool(
                    self._c.get(
                        "usage_log_rotate_daily", D.BRIDGE_USAGE_LOG_ROTATE_DAILY
                    )
                ),
                enabled=True,
            )
            return RotatingUsageLogWriter(cli_cfg)
        except Exception:  # noqa: BLE001 - лог опционален и не должен ронять стор; ошибка включённого sink-а — не штатное отключение (F-002)
            self._cli_init_failed = True
            return None

    def telemetry_gauges(self) -> dict[str, float]:
        """Наблюдаемые gauge-и волны 1 (DoD-2/6): rows_per_flush + spool lag (bytes) из чекпойнта ino/offset (не счётчики «было/стало»)."""
        try:
            lag = (
                self._spool.spool_lag_bytes()
                if hasattr(self._spool, "spool_lag_bytes")
                else 0.0
            )
            self._gauges["spool_lag_bytes"] = float(lag)
        except Exception:  # noqa: BLE001 - gauge не роняет стор
            self._gauges["spool_lag_bytes"] = 0.0
        return dict(self._gauges)

    def _write_usage_log(self, batch: list[tuple]) -> bool:
        """Подтвердить только полную запись пачки; исключение или короткая запись требуют retry."""
        try:
            writer = self._usage_log
            if writer is None:  # sink не сконфигурирован — ACK без ошибки (F-009)
                return True
            if not writer.is_enabled():
                return True
            if writer.write_rows(batch, NAMES) == len(batch):
                return True
        except Exception:  # noqa: BLE001 - продолжить другие sink-и
            self._bump("usage_log_errors")
            return False
        self._bump("usage_log_errors")
        return False

    def usage_log_status(self) -> dict[str, Any]:
        """Снапшот ротационного usage-лога (путь, ротации, ошибки) или признак «лог отключён»."""
        if self._usage_log is None:
            return {"enabled": False}
        try:
            return dict(self._usage_log.status_snapshot())
        except Exception:  # noqa: BLE001 - статус лога не должен ронять мост
            return {"enabled": False}

    def spool_status(self) -> dict[str, Any]:
        return self._spool.status_snapshot()

    def _write_spool_events(self, events: Sequence[Mapping[str, Any]]) -> int | None:
        rows = self._rows(events)
        if not rows:
            return 0
        written = self._persist_batch(rows)
        if written is not None:
            return written
        if self._last_store_ok:
            raise SinkDeliveryPending  # строка уже в БД: чекпойнт не двигаем, ждём остальные sink-и
        if self._store_failure_is_data:
            return None  # ядовитая строка: прежний путь bounded poison-quarantine, без HOL-stall
        raise SinkDeliveryPending  # транзиентный отказ БД: держим чекпойнт и повторяем

    def _ingest_spool(self, max_batches: int | None = None) -> int:
        if not self._ready:
            return 0
        return self._spool.ingest_batches(
            self._write_spool_events,
            as_int(self._c["batch_size"]),
            max_batches,
            on_drop=lambda n: self._bump("dropped_events", n),
            is_db_healthy=self.is_db_healthy,
        )

    def flush(self, max_batches: int | None = None) -> int:
        batches = itertools.islice(iter(self._drain, []), max_batches)
        return sum(self._store_batch(batch) for batch in batches) + self._ingest_spool(
            max_batches
        )

    def _guarded_flush(self, max_batches: int | None = None) -> None:
        try:
            self.flush(max_batches)
        except Exception:  # noqa: BLE001 - транзиентный сбой БД не должен убивать writer
            self._bump("dropped_events")

    def prune(self) -> None:
        with self._db_lock:
            if self._ready:
                cutoff = time.time() - as_float(self._c["retention_days"]) * 86400.0
                self._con.execute(
                    "DELETE FROM bridge_requests WHERE ts_epoch < ?", [cutoff]
                )
                self._con.execute(
                    "DELETE FROM bridge_requests WHERE ts_epoch <= "
                    "(SELECT ts_epoch FROM bridge_requests ORDER BY ts_epoch DESC LIMIT 1 OFFSET ?)",
                    [as_int(self._c["max_rows"])],
                )
                self._last_prune = time.monotonic()

    def _safe_prune(self) -> None:
        try:
            self.prune()
        except Exception:  # noqa: BLE001
            self._bump("prune_errors")
            self._last_prune = (
                time.monotonic()
                - as_float(self._c["prune_interval_s"])
                + as_float(self._c["prune_retry_s"])
            )

    def _prune_due(self) -> bool:
        return time.monotonic() - self._last_prune >= as_float(
            self._c["prune_interval_s"]
        )

    def _tick(self) -> None:
        self._guarded_flush(max(1, as_int(self._c["flush_max_batches"])))
        if self._prune_due():
            self._safe_prune()

    def _writer_loop(self) -> None:
        while not self._stop.wait(
            max(0.01, as_float(self._c["flush_interval_ms"]) / 1000.0)
        ):
            self._tick()
        self._guarded_flush()

    def _join_writer(self) -> None:
        thread = self._thread
        join: Any = getattr(thread, "join", None)
        if all((callable(join), thread is not threading.current_thread())):
            join(timeout=5.0)

    def close(self) -> None:
        """Идемпотентно: остановить writer, дописать очередь, закрыть usage-логи и соединение."""
        self._stop.set()
        self._join_writer()
        self._guarded_flush()
        for w in (self._usage_log, self._cli_usage_log):
            if w is not None:
                with contextlib.suppress(Exception):
                    w.close()
        self._usage_log, self._cli_usage_log = None, None
        with self._db_lock:
            self._ready = False
            close_quietly(self._con)
            self._con = None
