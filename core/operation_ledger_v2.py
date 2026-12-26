"""Журнал операций V2 с атомарным резервированием и восстановлением после сбоя."""
from __future__ import annotations

import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import ClassVar, Final
from uuid import uuid4

from core.agy_flag_config import read_agy_flag_bool
from core.state_paths import resolve_state_dir
from core.terminal_outcome_v2 import (
    LedgerAlreadyCompletedError, LedgerBlockedError, OperationPhase, TerminalOutcomeCode,
    parse_turn_record, resolve_outcome,
)

OP_LEDGER_V2_FLAG: Final[str] = "BRIDGE_AGY_OP_LEDGER_V2_ENABLED"
_PROC_OWNER_TOKEN: Final[str] = f"{os.getpid()}:{uuid4().hex}"
_SCHEMA: Final[str] = """CREATE TABLE IF NOT EXISTS operations_v2 (
    operation_id TEXT PRIMARY KEY, request_digest TEXT NOT NULL, phase TEXT NOT NULL,
    outcome_code TEXT NOT NULL, submit_count INTEGER NOT NULL, attempt_index INTEGER NOT NULL,
    owner_pid INTEGER NOT NULL, owner_token TEXT NOT NULL, created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL, expires_ts REAL NOT NULL)"""

def agy_op_ledger_v2_enabled() -> bool:
    return read_agy_flag_bool(OP_LEDGER_V2_FLAG, default=False)

def resolve_ledger_v2_path() -> Path:
    value = os.getenv("BRIDGE_AGY_OP_LEDGER_V2_PATH", "").strip()
    return Path(value).expanduser() if value else resolve_state_dir() / "agy-operation-ledger-v2.sqlite3"

@dataclass(frozen=True, slots=True)
class LedgerV2Config:
    ttl_s: int = 86_400
    busy_timeout_ms: int = 5_000
    max_active: int = 100
    max_queue: int = 20

    def __post_init__(self) -> None:
        if self.ttl_s <= 0 or self.busy_timeout_ms < 0:
            raise ValueError("Требуются ttl_s > 0 и busy_timeout_ms >= 0")
        if self.max_active < 1 or self.max_queue < 0:
            raise ValueError("Требуются max_active >= 1 и max_queue >= 0")

    @classmethod
    def from_env(cls) -> LedgerV2Config:
        return cls(ttl_s=int(os.getenv("BRIDGE_AGY_OP_LEDGER_V2_TTL_S", "86400")),
                   busy_timeout_ms=int(os.getenv("BRIDGE_AGY_OP_LEDGER_V2_BUSY_TIMEOUT_MS", "5000")),
                   max_active=int(os.getenv("BRIDGE_AGY_OP_LEDGER_V2_MAX_ACTIVE", "100")),
                   max_queue=int(os.getenv("BRIDGE_AGY_OP_LEDGER_V2_MAX_QUEUE", "20")))

@dataclass(frozen=True, slots=True)
class LedgerRecord:
    operation_id: str
    request_digest: str
    phase: OperationPhase
    outcome_code: str
    submit_count: int
    attempt_index: int
    owner_pid: int
    owner_token: str
    created_ts: float
    updated_ts: float
    expires_ts: float

@dataclass(frozen=True, slots=True)
class LedgerDecision:
    allowed: bool
    phase: OperationPhase | None
    outcome: TerminalOutcomeCode | None
    submit_count: int
    reason: str

_DISABLED: Final[LedgerDecision] = LedgerDecision(True, None, None, 0, "disabled")

def _secure_path(path: Path, *, create: bool = False) -> None:
    flags = os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    except FileNotFoundError:
        if create:
            raise
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Ожидался обычный файл журнала: {path}")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)

def _lookup(db: sqlite3.Connection, operation_id: str) -> LedgerRecord | None:
    row = db.execute("SELECT * FROM operations_v2 WHERE operation_id=?", (operation_id,)).fetchone()
    if row is None:
        return None
    return LedgerRecord(row[0], row[1], OperationPhase[str(row[2]).upper()], row[3], row[4],
                        row[5], row[6], row[7], row[8], row[9], row[10])

class OperationLedgerV2:
    # Общая блокировка защищает POSIX-блокировки inode между экземплярами журнала.
    _lock: ClassVar[threading.RLock] = threading.RLock()

    def __init__(self, path: Path | None = None, *, config: LedgerV2Config | None = None,
                 enabled: Callable[[], bool] | None = None, owner_token: str | None = None,
                 is_owner_alive: Callable[[int, str], bool] | None = None) -> None:
        self._path = path
        self._provided_config = config
        self._enabled = enabled if enabled is not None else agy_op_ledger_v2_enabled
        self._owner_pid = os.getpid()
        self._owner_token = owner_token if owner_token is not None else _PROC_OWNER_TOKEN
        self._owner_alive = is_owner_alive if is_owner_alive is not None else self._default_owner_alive

    @cached_property
    def _config(self) -> LedgerV2Config:
        return self._provided_config or LedgerV2Config.from_env()

    def is_enabled(self) -> bool:
        return self._enabled()

    def _default_owner_alive(self, pid: int, token: str) -> bool:
        if pid == self._owner_pid:
            return token == self._owner_token
        if pid <= 0:
            return False
        match = re.fullmatch(r"([0-9]+):[0-9a-fA-F]+", token)
        if match is not None and match.group(1).lstrip("0") != str(pid):
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def _ensure_ready(self) -> Path:
        if self._path is None:
            self._path = resolve_ledger_v2_path()
        path = self._path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _secure_path(path, create=True)
        for suffix in ("-wal", "-shm"):
            _secure_path(Path(f"{path}{suffix}"))
        return path

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, closing(sqlite3.connect(self._ensure_ready(), isolation_level=None)) as db:
            db.execute(f"PRAGMA busy_timeout={int(self._config.busy_timeout_ms)}")
            mode = str((db.execute("PRAGMA journal_mode=WAL").fetchone() or ("",))[0]).lower()
            if mode != "wal":
                raise RuntimeError(f"SQLite WAL mode required, got {mode!r}")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
                yield db

    def admit_or_reject(self, operation_id: str, request_digest: str, *, queue_depth: int = 0,
                        active_count: int = 0) -> LedgerDecision:
        if not self.is_enabled():
            return _DISABLED
        if active_count < self._config.max_active and (queue_depth == 0 or queue_depth < self._config.max_queue):
            return LedgerDecision(True, OperationPhase.ADMITTED, None, 0, "admitted")
        with self._transaction() as db:
            now = time.time()
            db.execute("INSERT OR IGNORE INTO operations_v2 VALUES (?, ?, 'QUEUED', 'queue_overflow', "
                       "0, 0, ?, ?, ?, ?, ?)", (operation_id, request_digest, self._owner_pid,
                       self._owner_token, now, now, now + self._config.ttl_s))
        return LedgerDecision(False, OperationPhase.QUEUED, TerminalOutcomeCode.QUEUE_OVERFLOW, 0, "queue_overflow")

    def reserve(self, operation_id: str, request_digest: str, *, attempt_index: int = 1) -> LedgerDecision:
        if not self.is_enabled():
            return _DISABLED
        with self._transaction() as db:
            now = time.time()
            row = _lookup(db, operation_id)
            if row is not None:
                if row.phase in (OperationPhase.TERMINAL, OperationPhase.QUEUED) and row.expires_ts <= now:
                    db.execute("DELETE FROM operations_v2 WHERE operation_id=?", (operation_id,))
                elif (blocked := self._blocked(db, row, request_digest)) is not None:
                    return blocked
            db.execute("INSERT INTO operations_v2 VALUES (?, ?, 'RESERVED', '', 1, ?, ?, ?, ?, ?, ?) "
                       "ON CONFLICT(operation_id) DO UPDATE SET phase='RESERVED', outcome_code='', "
                       "submit_count=1, attempt_index=excluded.attempt_index, owner_pid=excluded.owner_pid, "
                       "owner_token=excluded.owner_token, updated_ts=excluded.updated_ts, expires_ts=excluded.expires_ts",
                       (operation_id, request_digest, attempt_index, self._owner_pid, self._owner_token,
                        now, now, now + self._config.ttl_s))
            return LedgerDecision(True, OperationPhase.RESERVED, None, 1, "reserved")

    def _blocked(self, db: sqlite3.Connection, row: LedgerRecord, digest: str) -> LedgerDecision | None:
        phase, count = row.phase, row.submit_count
        unknown = TerminalOutcomeCode.SUBMISSION_UNKNOWN
        if row.request_digest != digest:
            return LedgerDecision(False, phase, TerminalOutcomeCode.RESUME_CONFLICT, count, "digest_mismatch")
        if phase in (OperationPhase.RESERVED, OperationPhase.DISPATCHED):
            if self._owner_alive(row.owner_pid, row.owner_token):
                return LedgerDecision(False, phase, unknown, count, "already_reserved")
            self._set_unknown(db, row.operation_id)
            phase = OperationPhase.SUBMISSION_UNKNOWN
        if phase is OperationPhase.SUBMISSION_UNKNOWN:
            return LedgerDecision(False, phase, unknown, count, "submission_unknown")
        if phase is OperationPhase.TERMINAL:
            parsed = parse_turn_record({"outcome_code": row.outcome_code})
            return LedgerDecision(False, phase, parsed.code, count, "terminal_replay")
        if row.outcome_code in ("queue_overflow", "queue_timeout"):
            return LedgerDecision(False, phase, TerminalOutcomeCode(row.outcome_code), 0, row.outcome_code)
        return None

    def _set_unknown(self, db: sqlite3.Connection, operation_id: str) -> bool:
        now = time.time()
        return db.execute("UPDATE operations_v2 SET phase='submission_unknown', outcome_code='submission_unknown', "
                          "updated_ts=?, expires_ts=? WHERE operation_id=? AND upper(phase) IN ('RESERVED','DISPATCHED')",
                          (now, now + self._config.ttl_s, operation_id)).rowcount == 1

    def _mark_owned(self, operation_id: str, phase: OperationPhase, code: str) -> bool:
        if not self.is_enabled():
            return False
        with self._transaction() as db:
            now = time.time()
            name = code if phase is OperationPhase.SUBMISSION_UNKNOWN else phase.name
            return db.execute("UPDATE operations_v2 SET phase=?, outcome_code=?, updated_ts=?, expires_ts=? "
                              "WHERE operation_id=? AND owner_pid=? AND owner_token=? AND "
                              "(upper(phase)='RESERVED' OR (upper(phase)='DISPATCHED' AND "
                              "? IN ('TERMINAL','SUBMISSION_UNKNOWN')))",
                              (name, code, now, now + self._config.ttl_s, operation_id,
                               self._owner_pid, self._owner_token, phase.name)).rowcount == 1

    def mark_dispatched(self, operation_id: str) -> bool:
        return self._mark_owned(operation_id, OperationPhase.DISPATCHED, "")

    def mark_terminal(self, operation_id: str, outcome_code: TerminalOutcomeCode) -> bool:
        return self._mark_owned(operation_id, OperationPhase.TERMINAL, outcome_code.value)

    def mark_submission_unknown(self, operation_id: str) -> bool:
        return self._mark_owned(operation_id, OperationPhase.SUBMISSION_UNKNOWN, "submission_unknown")

    def recover_on_restart(self) -> int:
        if not self.is_enabled():
            return 0
        with self._transaction() as db:
            rows = db.execute("SELECT operation_id, owner_pid, owner_token FROM operations_v2 "
                              "WHERE upper(phase) IN ('RESERVED','DISPATCHED')").fetchall()
            return sum(self._set_unknown(db, op) for op, pid, token in rows
                       if not self._owner_alive(pid, token))

    def get_record(self, operation_id: str) -> LedgerRecord | None:
        if not self.is_enabled():
            return None
        path = self._path if self._path is not None else resolve_ledger_v2_path()
        if not path.exists():
            return None
        uri = path.absolute().as_uri() + "?mode=ro"
        with self._lock, closing(sqlite3.connect(uri, uri=True)) as db:
            try:
                return _lookup(db, operation_id)
            except sqlite3.OperationalError as exc:
                if "no such table: operations_v2" not in str(exc):
                    raise
                return None

    def phase_of(self, operation_id: str) -> OperationPhase | None:
        row = self.get_record(operation_id)
        return row.phase if row is not None else None

    def purge_expired(self, now_ts: float | None = None) -> int:
        if not self.is_enabled():
            return 0
        with self._transaction() as db:
            now = time.time() if now_ts is None else now_ts
            return db.execute("DELETE FROM operations_v2 WHERE expires_ts<=? AND "
                              "upper(phase) NOT IN ('RESERVED','DISPATCHED')", (now,)).rowcount

def check_v2_pre_dispatch(ledger: OperationLedgerV2 | None, operation_id: str, request_digest: str,
                          *, attempt_index: int = 1) -> LedgerDecision:
    if ledger is None or not ledger.is_enabled():
        return _DISABLED
    decision = ledger.reserve(operation_id, request_digest, attempt_index=attempt_index)
    if not decision.allowed:
        outcome = resolve_outcome(decision.outcome or TerminalOutcomeCode.SUBMISSION_UNKNOWN,
                                  operation_id=operation_id, detail=decision.reason)
        if outcome.code is TerminalOutcomeCode.COMPLETED:
            raise LedgerAlreadyCompletedError(outcome, submit_count=decision.submit_count)
        raise LedgerBlockedError(outcome, submit_count=decision.submit_count)
    return decision
