"""Fail-closed, write-ahead operation ownership and retry accounting."""
from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from fnmatch import fnmatchcase
import os
import stat
import sqlite3
import time
import threading
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import cast

from core.runtime_env import flag_enabled
from core.retry_control import DEFAULT_LEDGER_ATTEMPTS, HARD_LEDGER_ATTEMPTS
from core.sse_terminal_contract import TerminalReasonCode as Reason
from core.state_paths import resolve_state_dir


class OperationState(StrEnum):
    NEW = 'NEW'
    IN_FLIGHT = 'IN_FLIGHT'
    UNCOMMITTED = 'UNCOMMITTED'
    PUBLISH_INTENT = 'PUBLISH_INTENT'
    PUBLISHED = 'PUBLISHED'
    TERMINAL = 'TERMINAL'
    UNKNOWN = 'UNKNOWN'


def _setting(name: str, default: int) -> int:
    return int(os.environ.get('BRIDGE_OPERATION_LEDGER_' + name, default))


def _route_patterns() -> tuple[str, ...]:
    raw = os.environ.get('BRIDGE_OPERATION_LEDGER_NO_OPERATION_ID_ATTEMPT_ROUTES', '')
    return tuple(part.strip() for part in raw.split(',') if part.strip())


@dataclass(frozen=True)
class LedgerConfig:
    default_attempt_cap: int = field(default_factory=lambda: _setting('DEFAULT_ATTEMPT_CAP', DEFAULT_LEDGER_ATTEMPTS))
    hard_attempt_cap: int = field(default_factory=lambda: _setting('HARD_ATTEMPT_CAP', HARD_LEDGER_ATTEMPTS))
    untrusted_attempt_cap: int = field(default_factory=lambda: _setting('UNTRUSTED_ATTEMPT_CAP', 1))
    no_operation_id_attempt_routes: tuple[str, ...] = field(default_factory=_route_patterns)
    ttl_seconds: int = field(default_factory=lambda: _setting('TTL_SECONDS', 86_400))
    busy_timeout_ms: int = field(default_factory=lambda: _setting('BUSY_TIMEOUT_MS', 5_000))

    def __post_init__(self) -> None:
        if not (1 <= self.default_attempt_cap <= self.hard_attempt_cap <= HARD_LEDGER_ATTEMPTS):
            raise ValueError('invalid ledger attempt caps')
        if not (1 <= self.untrusted_attempt_cap <= self.hard_attempt_cap) or self.ttl_seconds < 86_400 or self.busy_timeout_ms < 0:
            raise ValueError('unsafe ledger configuration: TTL must be >= 86400 and cap within hard limit')


@dataclass(frozen=True)
class AttemptOptions:
    requested_budget: int | None = None
    trusted_caller: bool = False
    hash_mismatch: bool = False


@dataclass(frozen=True)
class AttemptDecision:
    allowed: bool
    attempt: int
    max_attempts: int
    state: OperationState
    reason_code: str


def durable_retry_ledger_enabled() -> bool:
    # flag_enabled has an implicit False default; broken dynamic snapshots fail closed.
    return flag_enabled('BRIDGE_DURABLE_RETRY_LEDGER')


def resolve_ledger_path() -> Path:
    explicit = os.environ.get('BRIDGE_OPERATION_LEDGER_PATH')
    return Path(explicit).expanduser() if explicit else resolve_state_dir() / 'retry-ledger.sqlite3'


_PROCESS_LEDGERS: dict[Path, DurableOperationLedger] = {}
_PROCESS_LEDGER_LOCK = threading.Lock()


def get_process_ledger(path: Path | None = None) -> DurableOperationLedger:
    selected = path if path is not None else resolve_ledger_path()
    key = selected.resolve()
    with _PROCESS_LEDGER_LOCK:
        ledger = _PROCESS_LEDGERS.get(key)
        if ledger is None or ledger.owner_pid != os.getpid():
            ledger = DurableOperationLedger(selected)
            if ledger.available:
                _PROCESS_LEDGERS[key] = ledger
        return ledger


class DurableOperationLedger:
    def __init__(self, path: Path | None = None, config: LedgerConfig | None = None) -> None:
        self._io_lock = threading.RLock()
        self.owner_token: str = uuid.uuid4().hex
        self.owner_pid: int = os.getpid()
        self.path: Path = path if path is not None else resolve_ledger_path()
        self.config: LedgerConfig | None = None
        self.available: bool = False
        self.marked_unknown: int = 0
        try:
            self.config = config or LedgerConfig()
            with self._io_lock:
                self._secure_directory()
                self._secure_files(create_db=True)
                self._initialize()
                self.available = True
                self.marked_unknown = self.recover_stale_in_flight()
        except (sqlite3.Error, OSError, ValueError):
            self.available = False

    def _connect(self) -> sqlite3.Connection:
        if self.config is None:
            raise sqlite3.OperationalError('invalid ledger configuration')
        self._secure_directory()
        self._secure_files(create_db=False)
        conn = sqlite3.connect(self.path, timeout=self.config.busy_timeout_ms / 1000)
        try:
            conn.row_factory = sqlite3.Row
            _ = conn.execute(f'PRAGMA busy_timeout={self.config.busy_timeout_ms}')
            _ = conn.execute('PRAGMA synchronous=FULL')
            return conn
        except sqlite3.Error:
            conn.close()
            raise

    def _initialize(self) -> None:
        with self._transaction() as conn:
            _ = conn.execute('PRAGMA journal_mode=WAL')
            _ = conn.execute('''CREATE TABLE IF NOT EXISTS operations (
                operation_id TEXT NOT NULL, route TEXT NOT NULL, body_sha256 TEXT NOT NULL,
                state TEXT NOT NULL, attempts INTEGER NOT NULL, max_attempts INTEGER NOT NULL,
                owner_pid INTEGER NOT NULL, owner_token TEXT NOT NULL,
                created_ts REAL NOT NULL, updated_ts REAL NOT NULL, expires_ts REAL NOT NULL,
                PRIMARY KEY (operation_id, route))''')
            _ = conn.execute('CREATE INDEX IF NOT EXISTS operations_expiry ON operations(expires_ts)')

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # POSIX closes release inode locks: serialize validation through connection close.
        with self._io_lock:
            conn = self._connect()
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

    def _secure_directory(self) -> None:
        parent = self.path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError('unsafe ledger directory')
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)

    def _secure_files(self, create_db: bool) -> None:
        for suffix in ('', '-wal', '-shm'):
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            if not suffix and create_db:
                flags |= os.O_CREAT
            try:
                fd = os.open(str(self.path) + suffix, flags, 0o600)
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError('ledger file is not a regular file')
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)

    def _stale_owner(self, pid: int, token: str) -> bool:
        if pid == self.owner_pid:
            return token != self.owner_token
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        return False

    def recover_stale_in_flight(self) -> int:
        if not self.available:
            return 0
        try:
            with self._transaction() as conn:
                rows = conn.execute("SELECT DISTINCT owner_pid, owner_token FROM operations WHERE state='IN_FLIGHT'")
                owners = [(int(row[0]), str(row[1])) for row in rows]
                return sum(conn.execute("""UPDATE operations SET state='UNKNOWN', updated_ts=?
                    WHERE state='IN_FLIGHT' AND owner_pid=? AND owner_token=?""",
                    (time.time(), pid, token)).rowcount for pid, token in owners if self._stale_owner(pid, token))
        except (sqlite3.Error, OSError):
            return 0

    def _execute(self, sql: str, values: tuple[object, ...]) -> int:
        try:
            with self._transaction() as conn:
                return conn.execute(sql, values).rowcount
        except (sqlite3.Error, OSError):
            return 0

    @staticmethod
    def _unavailable() -> AttemptDecision:
        return AttemptDecision(False, 0, 0, OperationState.UNKNOWN, Reason.RETRY_LEDGER_UNAVAILABLE)

    def _route_allows_no_operation_id(self, route_id: str) -> bool:
        assert self.config is not None
        return bool(route_id) and any(fnmatchcase(route_id, pattern) for pattern in self.config.no_operation_id_attempt_routes)

    def attempt_cap(self, operation_id: str, options: AttemptOptions, *, route_id: str = '') -> int:
        assert self.config is not None
        if options.requested_budget == 0 or not options.trusted_caller:
            return 1
        # untrusted_attempt_cap is the backward-compatible knob for authenticated
        # callers without an operation id; unauthenticated callers remain at one.
        if not operation_id and not self._route_allows_no_operation_id(route_id):
            return 1
        value = options.requested_budget
        if value is not None and (type(value) is not int or value < 0):
            return 1
        cap = value if value is not None else (self.config.default_attempt_cap if operation_id else self.config.untrusted_attempt_cap)
        return min(cap, self.config.hard_attempt_cap if operation_id else self.config.untrusted_attempt_cap)

    def begin_attempt(self, operation_id: str, route: str, body_sha256: str,
                      options: AttemptOptions | None = None, *, route_id: str = '') -> AttemptDecision:
        options = options or AttemptOptions()
        if options.hash_mismatch:
            return AttemptDecision(False, 0, 0, OperationState.TERMINAL, Reason.UPSTREAM_PERMANENT)
        if not self.available:
            return self._unavailable()
        try:
            cap = self.attempt_cap(operation_id, options, route_id=route_id)
            if cap == 0:
                return AttemptDecision(False, 0, 0, OperationState.NEW, Reason.RETRY_BUDGET_EXHAUSTED)
            with self._transaction() as conn:
                _ = conn.execute('BEGIN IMMEDIATE')
                return self._admit(conn, (operation_id, route, body_sha256), cap)
        except (sqlite3.Error, OSError, ValueError):
            return self._unavailable()

    def _admit(self, conn: sqlite3.Connection, key: tuple[str, str, str], cap: int) -> AttemptDecision:
        assert self.config is not None
        op, route, digest = key
        now = time.time()
        _ = conn.execute('''INSERT OR IGNORE INTO operations VALUES
            (?, ?, ?, 'NEW', 0, ?, ?, ?, ?, ?, ?)''',
            (op, route, digest, cap, self.owner_pid, self.owner_token, now, now, now + self.config.ttl_seconds))
        row = cast(sqlite3.Row | None, conn.execute(
            'SELECT * FROM operations WHERE operation_id=? AND route=?', (op, route)).fetchone())
        assert row is not None
        state, attempts = OperationState(cast(str, row['state'])), int(cast(int, row['attempts']))
        cap = min(cap, int(cast(int, row['max_attempts'])))
        reason = self._refusal(row, digest, cap)
        if reason:
            return AttemptDecision(False, attempts, cap, state, reason)
        _ = conn.execute('''UPDATE operations SET state='IN_FLIGHT', attempts=attempts+1,
            max_attempts=?, owner_pid=?, owner_token=?, updated_ts=?
            WHERE operation_id=? AND route=?''', (cap, self.owner_pid, self.owner_token, now, op, route))
        return AttemptDecision(True, attempts + 1, cap, OperationState.IN_FLIGHT, '')

    @staticmethod
    def _refusal(row: sqlite3.Row, digest: str, cap: int) -> str:
        if row['body_sha256'] != digest:
            return Reason.UPSTREAM_PERMANENT
        if row['state'] == OperationState.IN_FLIGHT:
            return Reason.OPERATION_IN_FLIGHT
        if row['state'] not in (OperationState.NEW, OperationState.UNCOMMITTED):
            return Reason.OPERATION_ALREADY_COMMITTED
        if int(cast(int, row['attempts'])) >= cap:
            return Reason.RETRY_BUDGET_EXHAUSTED
        return ''

    def _transition(self, key: tuple[str, str], target: OperationState,
                    sources: tuple[OperationState, ...]) -> bool:
        if not self.available:
            return False
        placeholders = ','.join('?' for _ in sources)
        return self._execute(f'''UPDATE operations SET state=?, updated_ts=?
            WHERE operation_id=? AND route=? AND owner_token=? AND owner_pid=?
            AND state IN ({placeholders})''',
            (target, time.time(), *key, self.owner_token, self.owner_pid, *sources)) == 1

    def mark_publish_intent(self, operation_id: str, route: str) -> bool:
        return self._transition((operation_id, route), OperationState.PUBLISH_INTENT, (OperationState.IN_FLIGHT,))

    def mark_published(self, operation_id: str, route: str) -> bool:
        return self._transition((operation_id, route), OperationState.PUBLISHED, (OperationState.PUBLISH_INTENT,))

    def mark_uncommitted_failure(self, operation_id: str, route: str, *, permanent: bool = False) -> bool:
        target = OperationState.TERMINAL if permanent else OperationState.UNCOMMITTED
        return self._transition((operation_id, route), target, (OperationState.IN_FLIGHT,))

    def purge_expired(self, now_ts: float) -> int:
        if not self.available:
            return 0
        return self._execute('DELETE FROM operations WHERE expires_ts<=?', (now_ts,))
