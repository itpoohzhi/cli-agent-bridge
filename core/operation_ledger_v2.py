"""Журнал операций V2 с атомарным резервированием и восстановлением после сбоя."""
from __future__ import annotations
import atexit
import fcntl
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import ClassVar, Final
from uuid import uuid4
from core.agy_flag_config import read_agy_flag_bool
from core.state_paths import resolve_state_dir
from core.terminal_outcome_v2 import LedgerAlreadyCompletedError, LedgerBlockedError, OperationPhase, TerminalOutcomeCode, parse_turn_record, resolve_outcome
OP_LEDGER_V2_FLAG: Final[str] = "BRIDGE_AGY_OP_LEDGER_V2_ENABLED"
_proc_lock = threading.Lock()
_proc_state: tuple[int, str] | None = None
_locks: dict[tuple[str, int, str], int] = {}
_FLAGS: Final[int] = os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW
_SCHEMA: Final[str] = """CREATE TABLE IF NOT EXISTS operations_v2 (operation_id TEXT PRIMARY KEY, request_digest TEXT NOT NULL,
    phase TEXT NOT NULL, outcome_code TEXT NOT NULL, submit_count INTEGER NOT NULL, attempt_index INTEGER NOT NULL,
    owner_pid INTEGER NOT NULL, owner_token TEXT NOT NULL, created_ts REAL NOT NULL, updated_ts REAL NOT NULL, expires_ts REAL NOT NULL)"""
def agy_op_ledger_v2_enabled() -> bool: return read_agy_flag_bool(OP_LEDGER_V2_FLAG, default=False)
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
        prefix = "BRIDGE_AGY_OP_LEDGER_V2_"
        return cls(int(os.getenv(prefix + "TTL_S", "86400")), int(os.getenv(prefix + "BUSY_TIMEOUT_MS", "5000")),
                   int(os.getenv(prefix + "MAX_ACTIVE", "100")), int(os.getenv(prefix + "MAX_QUEUE", "20")))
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
def _lock_path(path: Path, pid: int, token: str) -> Path: return path.parent / f".{path.name}.owner-{pid}-{token.partition(':')[2]}.lock"
def _unlink_stale(stale: Iterable[Path]) -> None:
    for p in stale:
        with suppress(OSError):
            p.unlink()
@atexit.register
def _clear_locks() -> None:
    for (path, pid, token), fd in _locks.items():
        if pid == os.getpid():
            _unlink_stale((_lock_path(Path(path), pid, token),))
        with suppress(OSError):
            os.close(fd)
    _locks.clear()
def _before_fork() -> None: _proc_lock.acquire()
def _after_parent() -> None: _proc_lock.release()
def _after_fork() -> None:
    global _proc_lock, _proc_state
    _proc_lock, _proc_state, OperationLedgerV2._lock = threading.Lock(), None, threading.RLock()
    _clear_locks()
def _current_proc_owner() -> tuple[int, str]:
    global _proc_state
    with _proc_lock:
        pid = os.getpid()
        if _proc_state is None or _proc_state[0] != pid:
            _clear_locks()
            _proc_state = pid, f"{pid}:{uuid4().hex}"
        return _proc_state
def _owner_lock(path: Path, pid: int, token: str, *, hold: bool = False, stale: set[Path] | None = None) -> bool:
    with _proc_lock, ExitStack() as stack:
        key = (str(path.resolve()), pid, token)
        if key in _locks:
            return True
        lock = _lock_path(path, pid, token)
        fd = os.open(lock, _FLAGS | (os.O_CREAT if hold else 0), 0o600)
        stack.callback(os.close, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if hold:
                raise
            return True
        if hold:
            _locks[key] = fd
            stack.pop_all()
        elif stale is not None:
            stale.add(lock)
        return hold
def _secure_path(path: Path, *, create: bool = False) -> None:
    with ExitStack() as stack:
        fd = os.open(path, _FLAGS | (os.O_CREAT if create else 0), 0o600)
        stack.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Ожидался обычный файл журнала: {path}")
        os.fchmod(fd, 0o600)
def _lookup(db: sqlite3.Connection, operation_id: str) -> LedgerRecord | None:
    row = db.execute("SELECT * FROM operations_v2 WHERE operation_id=?", (operation_id,)).fetchone()
    return None if row is None else LedgerRecord(row[0], row[1], OperationPhase[str(row[2]).upper()], *row[3:])
class OperationLedgerV2:
    _lock: ClassVar[threading.RLock] = threading.RLock()
    def __init__(self, path: Path | None = None, *, config: LedgerV2Config | None = None, enabled: Callable[[], bool] | None = None,
                 owner_token: str | None = None, is_owner_alive: Callable[[int, str], bool] | None = None) -> None:
        self._path, self._provided_config, self._is_owner_alive = path, config, is_owner_alive
        self._enabled = enabled if enabled is not None else agy_op_ledger_v2_enabled
        self._owner_pid, self._fixed_token = os.getpid(), owner_token
        self._owned_ops: set[str] = set()
    @cached_property
    def _config(self) -> LedgerV2Config: return self._provided_config or LedgerV2Config.from_env()
    def is_enabled(self) -> bool: return self._enabled()
    def _owner(self) -> tuple[int, str]:
        if self._owner_pid != os.getpid():
            self._owned_ops.clear()
            self._owner_pid = os.getpid()
        return _current_proc_owner() if self._fixed_token is None else (self._owner_pid, self._fixed_token)
    def _owner_alive(self, pid: int, token: str, stale: set[Path] | None = None) -> bool:
        probe = self._is_owner_alive
        return probe(pid, token) if probe is not None else self._default_owner_alive(pid, token, ledger_path=self._path, stale=stale)
    def _default_owner_alive(self, pid: int, token: str, *, ledger_path: Path | None = None, stale: set[Path] | None = None) -> bool:
        cur_pid, cur_tok = self._owner()
        if pid == cur_pid:
            return token == cur_tok
        match = re.fullmatch(r"([0-9]+):[0-9a-fA-F]+", token)
        if pid <= 0 or (match is not None and match.group(1).lstrip("0") != str(pid)):
            return False
        if match is not None:
            with suppress(FileNotFoundError):
                return ledger_path is not None and _owner_lock(ledger_path, pid, token, stale=stale)
            return False
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError) as exc:
            return isinstance(exc, PermissionError)
        return True
    def _ensure_ready(self) -> Path:
        self._path = path = self._path or resolve_ledger_v2_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _secure_path(path, create=True)
        for suffix in ("-wal", "-shm"):
            with suppress(FileNotFoundError):
                _secure_path(Path(f"{path}{suffix}"))
        if self._fixed_token is None:
            _owner_lock(path, *self._owner(), hold=True)
        return path
    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, closing(sqlite3.connect(self._ensure_ready(), isolation_level=None)) as db:
            db.execute(f"PRAGMA busy_timeout={int(self._config.busy_timeout_ms)}")
            if (mode := str((db.execute("PRAGMA journal_mode=WAL").fetchone() or ("",))[0]).lower()) != "wal":
                raise RuntimeError(f"SQLite WAL mode required, got {mode!r}")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
                yield db
    def admit_or_reject(self, operation_id: str, request_digest: str, *, queue_depth: int = 0, active_count: int = 0) -> LedgerDecision:
        if not self.is_enabled():
            return _DISABLED
        if active_count < self._config.max_active and (queue_depth == 0 or queue_depth < self._config.max_queue):
            return LedgerDecision(True, OperationPhase.ADMITTED, None, 0, "admitted")
        with self._transaction() as db:
            now = time.time()
            db.execute("INSERT OR IGNORE INTO operations_v2 VALUES (?, ?, 'QUEUED', 'queue_overflow', 0, 0, ?, ?, ?, ?, ?)",
                       (operation_id, request_digest, *self._owner(), now, now, now + self._config.ttl_s))
        return LedgerDecision(False, OperationPhase.QUEUED, TerminalOutcomeCode.QUEUE_OVERFLOW, 0, "queue_overflow")
    def reserve(self, operation_id: str, request_digest: str, *, attempt_index: int = 1) -> LedgerDecision:
        if not self.is_enabled():
            return _DISABLED
        with self._lock:
            with self._transaction() as db:
                now, row = time.time(), _lookup(db, operation_id)
                if row and row.phase in (OperationPhase.TERMINAL, OperationPhase.QUEUED) and row.expires_ts <= now:
                    db.execute("DELETE FROM operations_v2 WHERE operation_id=?", (operation_id,))
                elif row and (blocked := self._blocked(db, row, request_digest)) is not None:
                    return blocked
                db.execute("""INSERT INTO operations_v2 VALUES (?, ?, 'RESERVED', '', 1, ?, ?, ?, ?, ?, ?) ON CONFLICT(operation_id) DO UPDATE SET
                    phase='RESERVED', outcome_code='', submit_count=1, attempt_index=excluded.attempt_index, owner_pid=excluded.owner_pid,
                    owner_token=excluded.owner_token, updated_ts=excluded.updated_ts, expires_ts=excluded.expires_ts""",
                    (operation_id, request_digest, attempt_index, *self._owner(), now, now, now + self._config.ttl_s))
            self._owned_ops.add(operation_id)
        return LedgerDecision(True, OperationPhase.RESERVED, None, 1, "reserved")
    def _blocked(self, db: sqlite3.Connection, row: LedgerRecord, digest: str) -> LedgerDecision | None:
        phase, count, unknown, code = row.phase, row.submit_count, TerminalOutcomeCode.SUBMISSION_UNKNOWN, row.outcome_code
        if row.request_digest != digest:
            return LedgerDecision(False, phase, TerminalOutcomeCode.RESUME_CONFLICT, count, "digest_mismatch")
        if phase in (OperationPhase.RESERVED, OperationPhase.DISPATCHED):
            stale: set[Path] = set()
            if self._owner_alive(row.owner_pid, row.owner_token, stale):
                return LedgerDecision(False, phase, unknown, count, "already_reserved")
            self._set_unknown(db, row.operation_id)
            _unlink_stale(stale)
            phase = OperationPhase.SUBMISSION_UNKNOWN
        if phase is OperationPhase.SUBMISSION_UNKNOWN:
            return LedgerDecision(False, phase, unknown, count, "submission_unknown")
        if phase is OperationPhase.TERMINAL:
            return LedgerDecision(False, phase, parse_turn_record({"outcome_code": code}).code, count, "terminal_replay")
        return LedgerDecision(False, phase, TerminalOutcomeCode(code), 0, code) if code in ("queue_overflow", "queue_timeout") else None
    def _set_unknown(self, db: sqlite3.Connection, operation_id: str) -> bool:
        now = time.time()
        return db.execute("""UPDATE operations_v2 SET phase='SUBMISSION_UNKNOWN', outcome_code='submission_unknown', updated_ts=?, expires_ts=?
            WHERE operation_id=? AND upper(phase) IN ('RESERVED','DISPATCHED')""", (now, now + self._config.ttl_s, operation_id)).rowcount == 1
    def _can_mutate(self, operation_id: str, phase: OperationPhase) -> bool:
        return self.is_enabled() or (phase in (OperationPhase.TERMINAL, OperationPhase.SUBMISSION_UNKNOWN)
                                     and self._owner_pid == os.getpid() and operation_id in self._owned_ops)
    def _mark_owned(self, operation_id: str, phase: OperationPhase, code: str, expected_digest: str | None = None) -> bool:
        with self._lock:
            if not self._can_mutate(operation_id, phase):
                return False
            with self._transaction() as db:
                now, name, args = time.time(), phase.name, (operation_id, *self._owner(), expected_digest, expected_digest)
                where = " WHERE operation_id=? AND owner_pid=? AND owner_token=? AND (? IS NULL OR request_digest=?)"
                updated = db.execute("UPDATE operations_v2 SET phase=?, outcome_code=?, updated_ts=?, expires_ts=?" + where + """
                    AND (upper(phase)='RESERVED' OR (upper(phase)='DISPATCHED' AND ? IN ('TERMINAL','SUBMISSION_UNKNOWN'))
                    OR (upper(phase)='SUBMISSION_UNKNOWN' AND ?='TERMINAL'))""", (name, code, now, now + self._config.ttl_s, *args, name, name)).rowcount
                if not updated and (phase is OperationPhase.DISPATCHED or not db.execute(
                        "SELECT 1 FROM operations_v2" + where + " AND upper(phase)=? AND outcome_code=?", (*args, name, code)).fetchone()):
                    return False
            if phase is OperationPhase.TERMINAL:
                self._owned_ops.discard(operation_id)
            return True
    def mark_dispatched(self, operation_id: str, *, expected_digest: str | None = None) -> bool:
        return self._mark_owned(operation_id, OperationPhase.DISPATCHED, "", expected_digest)
    def mark_terminal(self, operation_id: str, outcome_code: TerminalOutcomeCode) -> bool:
        return self._mark_owned(operation_id, OperationPhase.TERMINAL, outcome_code.value)
    def mark_submission_unknown(self, operation_id: str) -> bool: return self._mark_owned(operation_id, OperationPhase.SUBMISSION_UNKNOWN, "submission_unknown")
    def recover_on_restart(self) -> int:
        if not self.is_enabled():
            return 0
        verdicts: dict[tuple[int, str], bool] = {}
        stale: set[Path] = set()
        with self._transaction() as db:
            rows = db.execute("SELECT operation_id, owner_pid, owner_token FROM operations_v2 WHERE upper(phase) IN ('RESERVED','DISPATCHED')").fetchall()
            for _, pid, token in rows:
                if (pid, token) not in verdicts:
                    verdicts[pid, token] = self._owner_alive(pid, token, stale)
            count = sum(self._set_unknown(db, op) for op, pid, token in rows if not verdicts[pid, token])
        _unlink_stale(stale)
        return count
    def get_record(self, operation_id: str) -> LedgerRecord | None:
        if not self.is_enabled() or not (path := self._path or resolve_ledger_v2_path()).exists():
            return None
        with self._lock, closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            try:
                return _lookup(db, operation_id)
            except sqlite3.OperationalError as exc:
                if "no such table: operations_v2" not in str(exc):
                    raise
                return None
    def phase_of(self, operation_id: str) -> OperationPhase | None: return row.phase if (row := self.get_record(operation_id)) is not None else None
    def purge_expired(self, now_ts: float | None = None) -> int:
        if not self.is_enabled():
            return 0
        with self._lock:
            with self._transaction() as db:
                now = time.time() if now_ts is None else now_ts
                where = " WHERE expires_ts<=? AND upper(phase) NOT IN ('RESERVED','DISPATCHED')"
                rows = db.execute("SELECT operation_id FROM operations_v2" + where, (now,)).fetchall()
                deleted = db.execute("DELETE FROM operations_v2" + where, (now,)).rowcount
            self._owned_ops.difference_update(str(r[0]) for r in rows)
            return deleted
os.register_at_fork(before=_before_fork, after_in_parent=_after_parent, after_in_child=_after_fork)
def check_v2_pre_dispatch(ledger: OperationLedgerV2 | None, operation_id: str, request_digest: str, *, attempt_index: int = 1) -> LedgerDecision:
    decision = ledger.reserve(operation_id, request_digest, attempt_index=attempt_index) if ledger is not None and ledger.is_enabled() else _DISABLED
    if not decision.allowed:
        outcome = resolve_outcome(decision.outcome or TerminalOutcomeCode.SUBMISSION_UNKNOWN, operation_id=operation_id, detail=decision.reason)
        if outcome.code is TerminalOutcomeCode.COMPLETED:
            raise LedgerAlreadyCompletedError(outcome, submit_count=decision.submit_count)
        raise LedgerBlockedError(outcome, submit_count=decision.submit_count)
    return decision
