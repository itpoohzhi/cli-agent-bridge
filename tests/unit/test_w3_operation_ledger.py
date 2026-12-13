from __future__ import annotations

from pathlib import Path

from core.operation_ledger import AttemptOptions, DurableOperationLedger, OperationState


import sqlite3
import os
import subprocess
import sys
import time

import pytest

from core.operation_ledger import LedgerConfig, durable_retry_ledger_enabled, resolve_ledger_path


def test_budget_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / 'ledger.sqlite3'
    for _ in range(2):
        ledger = DurableOperationLedger(path)
        for _ in range(2):
            decision = ledger.begin_attempt('op', '/chat', 'hash', AttemptOptions(trusted_caller=True))
            assert decision.allowed
            assert ledger.mark_uncommitted_failure('op', '/chat')
    decision = DurableOperationLedger(path).begin_attempt('op', '/chat', 'hash', AttemptOptions(trusted_caller=True))
    assert not decision.allowed
    assert decision.reason_code == 'RETRY_BUDGET_EXHAUSTED'
    assert decision.state == OperationState.UNCOMMITTED

TRUSTED = AttemptOptions(trusted_caller=True)


@pytest.mark.parametrize('success_attempt', [2, 3, 4])
def test_success_at_each_allowed_attempt(tmp_path: Path, success_attempt: int) -> None:
    ledger = DurableOperationLedger(tmp_path / 'ledger')
    for number in range(1, success_attempt + 1):
        decision = ledger.begin_attempt('op', 'route', 'hash', TRUSTED)
        assert (decision.allowed, decision.attempt, decision.max_attempts) == (True, number, 4)
        if number < success_attempt:
            assert ledger.mark_uncommitted_failure('op', 'route')
    assert ledger.mark_publish_intent('op', 'route')
    assert ledger.mark_published('op', 'route')
    assert ledger.begin_attempt('op', 'route', 'hash', TRUSTED).reason_code == 'OPERATION_ALREADY_COMMITTED'


@pytest.mark.parametrize(('operation', 'options', 'cap'), [
    ('op', AttemptOptions(100, True), 10),
    ('op', AttemptOptions(10, False), 1),
    ('', AttemptOptions(10, True), 1),
    ('op', AttemptOptions(0, True), 1),
    ('op', AttemptOptions(-1, True), 1),
])
def test_caps(tmp_path: Path, operation: str, options: AttemptOptions, cap: int) -> None:
    ledger = DurableOperationLedger(tmp_path / 'ledger')
    for number in range(1, cap + 1):
        decision = ledger.begin_attempt(operation, 'route', 'hash', options)
        assert (decision.allowed, decision.attempt, decision.max_attempts) == (True, number, cap)
        assert ledger.mark_uncommitted_failure(operation, 'route')
    assert ledger.begin_attempt(operation, 'route', 'hash', options).reason_code == 'RETRY_BUDGET_EXHAUSTED'


def test_hash_and_owner_conflict(tmp_path: Path) -> None:
    ledger = DurableOperationLedger(tmp_path / 'ledger')
    assert ledger.begin_attempt('op', 'r', 'a', TRUSTED).allowed
    assert ledger.begin_attempt('op', 'r', 'b', TRUSTED).reason_code == 'UPSTREAM_PERMANENT'
    assert ledger.begin_attempt('op', 'r', 'a', TRUSTED).reason_code == 'OPERATION_IN_FLIGHT'
    other = DurableOperationLedger(tmp_path / 'ledger')
    assert other.marked_unknown == 1
    assert other.recover_stale_in_flight() == 0
    assert other.begin_attempt('op', 'r', 'a', TRUSTED).state == OperationState.UNKNOWN
    assert not ledger.mark_publish_intent('op', 'r')


@pytest.mark.parametrize('target', ['permanent', 'intent', 'published'])
def test_fences(tmp_path: Path, target: str) -> None:
    ledger = DurableOperationLedger(tmp_path / 'ledger')
    assert ledger.begin_attempt('op', 'r', 'a', TRUSTED).allowed
    if target == 'permanent':
        assert ledger.mark_uncommitted_failure('op', 'r', permanent=True)
    else:
        assert ledger.mark_publish_intent('op', 'r')
        if target == 'published':
            assert ledger.mark_published('op', 'r')
    assert not ledger.mark_uncommitted_failure('op', 'r')
    decision = ledger.begin_attempt('op', 'r', 'a', TRUSTED)
    assert not decision.allowed
    assert decision.reason_code == 'OPERATION_ALREADY_COMMITTED'


def test_real_two_process_recovery_and_budget(tmp_path: Path) -> None:
    script = '''
import json, sys
from pathlib import Path
from core.operation_ledger import DurableOperationLedger, AttemptOptions
ledger = DurableOperationLedger(Path(sys.argv[1]))
print(json.dumps({'recovered': ledger.marked_unknown}))
for _ in range(2):
    decision = ledger.begin_attempt('op', 'r', 'hash', AttemptOptions(trusted_caller=True))
    assert decision.allowed
    print(decision.attempt)
    assert ledger.mark_uncommitted_failure('op', 'r')
if sys.argv[2] == 'first':
    assert ledger.begin_attempt('crash', 'r', 'hash', AttemptOptions(trusted_caller=True)).allowed
else:
    assert ledger.marked_unknown == 1
    assert not ledger.begin_attempt('crash', 'r', 'hash', AttemptOptions(trusted_caller=True)).allowed
    denied = ledger.begin_attempt('op', 'r', 'hash', AttemptOptions(trusted_caller=True))
    assert denied.reason_code == 'RETRY_BUDGET_EXHAUSTED'
    assert denied.attempt == 4
'''
    outputs = [subprocess.run([sys.executable, '-c', script, str(tmp_path / 'ledger'), stage],
                              check=True, capture_output=True, text=True).stdout.splitlines()
               for stage in ('first', 'second')]
    assert outputs == [['{"recovered": 0}', '1', '2'], ['{"recovered": 1}', '3', '4']]


def test_ttl_permissions_and_wal(tmp_path: Path) -> None:
    path = tmp_path / 'private' / 'ledger'
    before = time.time()
    ledger = DurableOperationLedger(path)
    assert ledger.begin_attempt('op', 'r', 'hash', TRUSTED).allowed
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    with sqlite3.connect(path) as conn:
        created, updated, expires = conn.execute('SELECT created_ts, updated_ts, expires_ts FROM operations').fetchone()
        assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
    assert created >= before and updated == created and expires - created >= 86400
    assert ledger.purge_expired(expires - 0.001) == 0
    assert ledger.purge_expired(expires) == 1
    assert ledger.begin_attempt('op', 'r', 'new', TRUSTED).attempt == 1
    with pytest.raises(ValueError, match='TTL'):
        LedgerConfig(ttl_seconds=86399)


def test_sqlite_and_os_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / 'ledger'
    ledger = DurableOperationLedger(path)
    def broken_connect(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        raise sqlite3.OperationalError('unavailable')
    monkeypatch.setattr(sqlite3, 'connect', broken_connect)
    assert ledger.begin_attempt('op', 'r', 'hash', TRUSTED).reason_code == 'RETRY_LEDGER_UNAVAILABLE'
    assert DurableOperationLedger(path).begin_attempt('op', 'r', 'hash').reason_code == 'RETRY_LEDGER_UNAVAILABLE'
    assert DurableOperationLedger(path / 'no' / 'db').begin_attempt('op', 'r', 'hash').reason_code == 'RETRY_LEDGER_UNAVAILABLE'


def test_dynamic_flag_config_and_kill_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dynamic = tmp_path / 'dynamic.json'
    monkeypatch.setenv('BRIDGE_DYNAMIC_CONFIG_PATH', str(dynamic))
    monkeypatch.setenv('BRIDGE_DURABLE_RETRY_LEDGER', '1')
    monkeypatch.setenv('BRIDGE_OPERATION_LEDGER_PATH', str(tmp_path / 'ledger'))
    assert durable_retry_ledger_enabled()
    ledger = DurableOperationLedger()
    assert ledger.available and resolve_ledger_path() == ledger.path
    dynamic.write_text('{"BRIDGE_DURABLE_RETRY_LEDGER": false}')
    assert not durable_retry_ledger_enabled()
    assert ledger.path.exists()
    dynamic.write_text('{broken')
    assert not durable_retry_ledger_enabled()
    dynamic.write_text('{}')
    monkeypatch.setenv('BRIDGE_DURABLE_RETRY_LEDGER', '0')
    assert not durable_retry_ledger_enabled()
    assert ledger.path.exists()
    monkeypatch.delenv('BRIDGE_OPERATION_LEDGER_PATH')
    monkeypatch.setenv('BRIDGE_STATE_DIR', str(tmp_path))
    assert resolve_ledger_path() == tmp_path / 'retry-ledger.sqlite3'


def test_env_caps_and_invalid_ttl_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('BRIDGE_OPERATION_LEDGER_DEFAULT_ATTEMPT_CAP', '6')
    monkeypatch.setenv('BRIDGE_OPERATION_LEDGER_HARD_ATTEMPT_CAP', '7')
    ledger = DurableOperationLedger(tmp_path / 'ledger')
    assert ledger.begin_attempt('op', 'r', 'h', TRUSTED).max_attempts == 6
    monkeypatch.setenv('BRIDGE_OPERATION_LEDGER_TTL_SECONDS', '86399')
    assert DurableOperationLedger(tmp_path / 'invalid').begin_attempt('op', 'r', 'h').reason_code == 'RETRY_LEDGER_UNAVAILABLE'


@pytest.mark.parametrize(('operation', 'trusted'), [('op', False), ('', True), ('op', True)])
def test_refusal_does_not_poison_operation(tmp_path: Path, operation: str, trusted: bool) -> None:
    """W3 #2: invalid hash refuses without persisting an operation."""
    from core.malformed_tool_policy import extract_retry_context
    headers = {'X-Bridge-Retry-Budget': '0', 'X-Bridge-Request-Hash': 'wrong'}
    context = extract_retry_context(headers, b'body', trusted)
    ledger = DurableOperationLedger(tmp_path / 'ledger')
    decision = ledger.begin_attempt(operation, 'r', context.body_sha256, context.options)
    assert not decision.allowed
    assert decision.reason_code == 'UPSTREAM_PERMANENT'
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute('SELECT count(*) FROM operations').fetchone()[0] == 0
    assert ledger.begin_attempt(operation, 'r', context.body_sha256, TRUSTED).allowed


@pytest.mark.parametrize(('operation', 'trusted'), [('op', False), ('', True), ('op', True), ('', False)])
@pytest.mark.parametrize('published', [False, True])
def test_zero_retry_budget_allows_one_primary_attempt_and_zero_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, trusted: bool, published: bool,
) -> None:
    from types import SimpleNamespace
    from core.malformed_tool_policy import extract_retry_context
    from core.request_retry_budget import LedgerRetryReservation, begin_ledger_request, ledger_request_scope

    headers = {'X-Bridge-Operation-Id': operation, 'X-Bridge-Retry-Budget': '0'}
    context = extract_retry_context(headers, b'body', trusted)
    ledger = DurableOperationLedger(tmp_path / 'ledger')
    first = ledger.begin_attempt(operation, 'r', context.body_sha256, context.options)
    assert (first.allowed, first.attempt, first.max_attempts) == (True, 1, 1)
    if published:
        assert ledger.mark_publish_intent(operation, 'r')
        assert ledger.mark_published(operation, 'r')
    else:
        assert ledger.mark_uncommitted_failure(operation, 'r', permanent=False)
    second = ledger.begin_attempt(operation, 'r', context.body_sha256, context.options)
    assert not second.allowed
    assert second.reason_code == ('OPERATION_ALREADY_COMMITTED' if published else 'RETRY_BUDGET_EXHAUSTED')

    monkeypatch.setenv('BRIDGE_DYNAMIC_CONFIG_PATH', str(tmp_path / 'dynamic.json'))
    monkeypatch.setenv('BRIDGE_DURABLE_RETRY_LEDGER', '1')
    monkeypatch.setenv('BRIDGE_OPERATION_LEDGER_PATH', str(tmp_path / 'reservation'))
    route = SimpleNamespace(handler=SimpleNamespace(headers=headers, path='/chat'), model_id='model',
                            ingress=SimpleNamespace(raw=b'body', hub_auth_ok=trusted))
    with ledger_request_scope(route):
        reservation = begin_ledger_request()
        assert isinstance(reservation, LedgerRetryReservation)
        assert reservation.max_total_attempts == 1
        assert reservation.reserved == 0
        with reservation.execution():
            assert not reservation.consume()
        assert not reservation.consume()


def test_foreign_live_process_is_not_recovered(tmp_path: Path) -> None:
    """W3 #1: recovery leaves a live worker alone, then fences its abandoned attempt."""
    script = '''
import sys
from pathlib import Path
from core.operation_ledger import DurableOperationLedger
ledger = DurableOperationLedger(Path(sys.argv[1]))
assert ledger.begin_attempt('live', 'r', 'h').allowed
print('ready', flush=True)
sys.stdin.readline()
'''
    path = tmp_path / 'ledger'
    with subprocess.Popen([sys.executable, '-c', script, str(path)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child:
        assert child.stdout is not None and child.stdin is not None
        assert child.stdout.readline().strip() == 'ready'
        ledger = DurableOperationLedger(path)
        assert ledger.marked_unknown == 0
        assert ledger.begin_attempt('live', 'r', 'h').reason_code == 'OPERATION_IN_FLIGHT'
        child.stdin.close()
        assert child.wait(timeout=10) == 0
    assert ledger.recover_stale_in_flight() == 1
    denied = ledger.begin_attempt('live', 'r', 'h')
    assert not denied.allowed and denied.state == OperationState.UNKNOWN


def test_transient_lock_does_not_disable_ledger(tmp_path: Path) -> None:
    """W3 #1: a busy SQLite call fails closed and the next call can succeed."""
    ledger = DurableOperationLedger(tmp_path / 'ledger', LedgerConfig(busy_timeout_ms=0))
    with sqlite3.connect(ledger.path) as lock:
        lock.execute('BEGIN IMMEDIATE')
        assert ledger.begin_attempt('op', 'r', 'h').reason_code == 'RETRY_LEDGER_UNAVAILABLE'
    assert ledger.available
    assert ledger.begin_attempt('op', 'r', 'h').allowed
    with sqlite3.connect(ledger.path) as lock:
        lock.execute('BEGIN IMMEDIATE')
        assert not ledger.mark_publish_intent('op', 'r')
    assert ledger.mark_publish_intent('op', 'r')


def test_symlink_parent_is_refused(tmp_path: Path) -> None:
    """W3 #5: an indirect ledger directory must fail closed."""
    target = tmp_path / 'target'
    target.mkdir()
    target.chmod(0o750)
    link = tmp_path / 'link'
    link.symlink_to(target, target_is_directory=True)
    assert not DurableOperationLedger(link / 'ledger').available
    assert not (target / 'ledger').exists()
    assert target.stat().st_mode & 0o777 == 0o750


@pytest.mark.parametrize('error_type', [sqlite3.OperationalError, OSError])
def test_process_cache_recovers_after_initialization_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[Exception],
) -> None:
    from core.operation_ledger import get_process_ledger
    path = tmp_path / 'ledger'
    def unavailable(_self: DurableOperationLedger) -> None:
        raise error_type('temporary initialization failure')
    with monkeypatch.context() as patch:
        patch.setattr(DurableOperationLedger, '_initialize', unavailable)
        failed = get_process_ledger(path)
        assert not failed.available
        assert failed.begin_attempt('op', 'r', 'h').reason_code == 'RETRY_LEDGER_UNAVAILABLE'
    recovered = get_process_ledger(path)
    assert recovered is not failed and recovered.available
    assert recovered.begin_attempt('op', 'r', 'h').allowed
    assert get_process_ledger(path) is recovered


@pytest.mark.parametrize('suffix', ['-wal', '-shm'])
@pytest.mark.parametrize('after_init', [False, True])
def test_symlink_sidecars_fail_closed_without_touching_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str, after_init: bool,
) -> None:
    path = tmp_path / 'ledger'
    ledger = DurableOperationLedger(path) if after_init else None
    target = tmp_path / 'target'
    _ = target.write_bytes(b'untouched target')
    target.chmod(0o640)
    before = target.stat()
    sidecar = Path(str(path) + suffix)
    sidecar.unlink(missing_ok=True)
    sidecar.symlink_to(target)
    def forbidden_connect(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        pytest.fail('SQLite opened before sidecar validation')
    monkeypatch.setattr(sqlite3, 'connect', forbidden_connect)
    if ledger is None:
        ledger = DurableOperationLedger(path)
        assert not ledger.available
    decision = ledger.begin_attempt('op', 'r', 'h')
    assert not decision.allowed and decision.reason_code == 'RETRY_LEDGER_UNAVAILABLE'
    assert sidecar.is_symlink()
    after = target.stat()
    assert (after.st_mode, after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (
        before.st_mode, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    assert target.read_bytes() == b'untouched target'


def test_dynamic_ledger_rollback_drill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dynamic = tmp_path / 'dynamic_config.json'
    _ = dynamic.write_text('{"BRIDGE_DURABLE_RETRY_LEDGER": true}')
    monkeypatch.setenv('BRIDGE_DYNAMIC_CONFIG_PATH', str(dynamic))
    monkeypatch.setenv('BRIDGE_DURABLE_RETRY_LEDGER', '1')
    assert durable_retry_ledger_enabled() is True
    ledger = DurableOperationLedger(tmp_path / 'ledger')
    assert ledger.begin_attempt('rollback', 'r', 'h').allowed
    assert ledger.mark_uncommitted_failure('rollback', 'r')
    old_mtime = dynamic.stat().st_mtime_ns
    started = time.monotonic()
    _ = dynamic.write_text('{"BRIDGE_DURABLE_RETRY_LEDGER": false}')
    os.utime(dynamic, ns=(old_mtime + 1_000_000_000, old_mtime + 1_000_000_000))
    while durable_retry_ledger_enabled() and time.monotonic() - started < 2.0:
        time.sleep(0.01)
    assert durable_retry_ledger_enabled() is False
    assert time.monotonic() - started < 2.0
    assert ledger.path.is_file()
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute('SELECT state, attempts FROM operations').fetchall() == [('UNCOMMITTED', 1)]


def test_process_cache_is_thread_safe_and_path_scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W3 #1: concurrent requests share one owner, configuration changes select another DB."""
    from concurrent.futures import ThreadPoolExecutor
    from core.operation_ledger import get_process_ledger
    path = tmp_path / 'ledger'
    monkeypatch.setenv('BRIDGE_OPERATION_LEDGER_PATH', str(path))
    with ThreadPoolExecutor(max_workers=8) as pool:
        ledgers = list(pool.map(lambda _: get_process_ledger(), range(16)))
    assert all(ledger is ledgers[0] for ledger in ledgers)
    assert get_process_ledger(tmp_path / '.' / 'ledger') is ledgers[0]
    monkeypatch.setenv('BRIDGE_OPERATION_LEDGER_PATH', str(tmp_path / 'other'))
    assert get_process_ledger() is not ledgers[0]


def test_permission_denied_pid_is_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W3 #1: inability to signal a foreign worker never authorizes recovery."""
    import os
    ledger = DurableOperationLedger(tmp_path / 'ledger')
    assert ledger.begin_attempt('op', 'r', 'h').allowed
    with sqlite3.connect(ledger.path) as conn:
        conn.execute('UPDATE operations SET owner_pid=?', (os.getpid() + 1,))
    def denied(pid: int, signal: int) -> None:
        raise PermissionError('foreign owner')
    monkeypatch.setattr(os, 'kill', denied)
    assert ledger.recover_stale_in_flight() == 0
    assert ledger.begin_attempt('op', 'r', 'h').reason_code == 'OPERATION_IN_FLIGHT'


@pytest.mark.parametrize('kind', ['fifo', 'directory'])
def test_rejects_non_regular_db_file(tmp_path: Path, kind: str) -> None:
    path = tmp_path / 'ledger'
    if kind == 'fifo':
        os.mkfifo(path, 0o640)
    else:
        path.mkdir(mode=0o750)
    before = path.stat()
    script = '''
import sqlite3, sys
from pathlib import Path
from core.operation_ledger import DurableOperationLedger

def forbidden_connect(*args, **kwargs):
    raise AssertionError('SQLite opened a non-regular DB')
sqlite3.connect = forbidden_connect
ledger = DurableOperationLedger(Path(sys.argv[1]))
assert not ledger.available
assert ledger.begin_attempt('op', 'r', 'h').reason_code == 'RETRY_LEDGER_UNAVAILABLE'
'''
    # Bound the regression: opening a FIFO must never hang the test runner.
    subprocess.run([sys.executable, '-c', script, str(path)], check=True, timeout=10,
                   capture_output=True, text=True)
    after = path.stat()
    assert (after.st_mode, after.st_ctime_ns) == (before.st_mode, before.st_ctime_ns)


def test_rejects_post_init_db_symlink_swap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / 'ledger'
    ledger = DurableOperationLedger(path)
    assert ledger.available
    target = tmp_path / 'target'
    target.write_bytes(b'untouched DB target')
    target.chmod(0o640)
    before = target.stat()
    path.unlink()
    path.symlink_to(target)

    def forbidden_connect(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        pytest.fail('SQLite opened before DB validation')

    monkeypatch.setattr(sqlite3, 'connect', forbidden_connect)
    with pytest.raises(OSError):
        ledger._connect()
    decision = ledger.begin_attempt('op', 'r', 'h')
    assert not decision.allowed and decision.reason_code == 'RETRY_LEDGER_UNAVAILABLE'
    after = target.stat()
    assert (after.st_mode, after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (
        before.st_mode, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    assert target.read_bytes() == b'untouched DB target'
    assert path.is_symlink()


def test_concurrent_threads_no_wal_lock_drop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading

    ledger = DurableOperationLedger(tmp_path / 'ledger', LedgerConfig(busy_timeout_ms=0))
    assert ledger.available
    barrier = threading.Barrier(4)
    counter_lock = threading.Lock()
    active = 0
    original_connect, original_open = sqlite3.connect, os.open
    guarded_paths = {str(ledger.path) + suffix for suffix in ('', '-wal', '-shm')}

    class TrackedConnection(sqlite3.Connection):
        def close(self) -> None:
            nonlocal active
            # Keep accounting active through SQLite's actual close.
            super().close()
            with counter_lock:
                active -= 1

    def tracked_connect(*args, **kwargs):
        nonlocal active
        conn = original_connect(*args, factory=TrackedConnection, **kwargs)
        with counter_lock:
            active += 1
            assert active == 1, 'overlapping ledger connections'
        # Yield while a connection is open to expose unprotected validation calls.
        time.sleep(0.001)
        return conn

    def guarded_open(path, flags, mode=0o777, *, dir_fd=None):
        if str(path) in guarded_paths:
            with counter_lock:
                assert active == 0, 'file validation could drop an active POSIX WAL lock'
        return original_open(path, flags, mode, dir_fd=dir_fd)

    def worker(index: int) -> None:
        for number in range(10):
            barrier.wait(timeout=10)
            operation = f'op-{index}-{number}'
            decision = ledger.begin_attempt(operation, 'r', 'h')
            assert decision.allowed and decision.attempt == 1
            if number % 2:
                assert ledger.mark_publish_intent(operation, 'r')
                assert ledger.mark_published(operation, 'r')
            else:
                assert ledger.mark_uncommitted_failure(operation, 'r', permanent=True)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', tracked_connect)
        patch.setattr(os, 'open', guarded_open)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(worker, range(4)))
    assert active == 0
    with sqlite3.connect(ledger.path) as conn:
        rows = conn.execute('SELECT operation_id, state, attempts FROM operations').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
    assert sorted(rows) == sorted(
        (f'op-{index}-{number}', 'PUBLISHED' if number % 2 else 'TERMINAL', 1)
        for index in range(4) for number in range(10))
