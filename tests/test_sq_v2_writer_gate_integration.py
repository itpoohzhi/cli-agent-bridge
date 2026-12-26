"""Интеграция гейта B-10 с файловым и memory-зеркалом карантина."""
from __future__ import annotations

import builtins
import errno
import fcntl
import hashlib
import io
import json
import logging
import os
import stat
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

import pytest
from pytest import LogCaptureFixture as CapLog, MonkeyPatch as MP

import core.quarantine_cache_sync as sync
from core.quarantine_v2_writer_gate import B10_CODE, GateLayer, SqStoreBoundError

KEY, SCOPE, NOW = "gpt-x|codex-bridge-http", "gpt-x@codex", 1_000_000.0
FLOCK = "<flock>"
EXPIRED_BOUND = {"old@codex": {"expires_at": NOW - 1, "reason": "quarantine_v2", "mirror_version": 1.0, "mirror_boot_id": "boot-1"}}

class FakeCache:
    def __init__(self) -> None:
        self.calls: list[tuple[str, float, str]] = []

    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
        self.calls.append((model_id, ttl_s, reason))

class OpaqueCache(FakeCache):
    def __init__(self) -> None:
        super().__init__()
        self._store = object()

@pytest.fixture(autouse=True)
def path(monkeypatch: MP, tmp_path: Path) -> Path:
    for name in [n for n in os.environ if n.startswith("BRIDGE_SQ_") or "V2" in n]:
        monkeypatch.delenv(name)
    monkeypatch.delenv("BRIDGE_SLIDING_QUARANTINE_ENABLED", raising=False)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent-dynamic.json"))
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(tmp_path / "cache.json"))
    return tmp_path / "cache.json"

def store(path: Path, data: bytes | Mapping[str, object]) -> str:
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    path.chmod(0o600)
    return sha(path)

def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def mirror(cache: sync.QuotaCache | None = None, mode: str = "enforcing", version: float | None = None) -> None:
    record: dict[str, object] = {"state": "QUARANTINE", "quarantine_until": NOW + 600, "last_event_at": NOW}
    sync.mirror_quarantine(KEY, record, NOW, mode, cache=cache, version=version)

def file_via_mirror(_path: Path) -> None:
    mirror()

def file_direct(path: Path) -> None:
    sync._record_file_429(path, SCOPE, 60.0, "quota", NOW)

def memory_via_mirror(cache: FakeCache) -> None:
    mirror(cache)

def memory_direct(cache: FakeCache) -> None:
    sync._record_memory_429(cache, SCOPE, NOW, lambda: (NOW + 60, 1.0))

file_writers = pytest.mark.parametrize("write", [file_via_mirror, file_direct])
memory_writers = pytest.mark.parametrize("write", [memory_via_mirror, memory_direct])
process_reasons = pytest.mark.parametrize("reason", ["env_binding", "sq_switch", "config_unreadable"])

def refusing(reason: str) -> Callable[..., None]:
    def gate(*args: object) -> None:
        assert args[-1] is os.environ
        assert not sync._MIRROR_ORDER_LOCK.locked()
        raise SqStoreBoundError(reason, GateLayer.STORE_UNREADABLE)
    return gate

def spy_flock(monkeypatch: MP, events: list[str]) -> list[str]:
    real = fcntl.flock
    def spy(fd: int, operation: int) -> None:
        events.append(FLOCK)
        real(fd, operation)
    monkeypatch.setattr(fcntl, "flock", spy)
    return events

def spy_opens(monkeypatch: MP) -> list[str]:
    opened: list[str] = []
    def wrap(real: Callable[..., object]) -> Callable[..., object]:
        def spy(file: object, *args: object, **kwargs: object) -> object:
            opened.append(str(file))
            return real(file, *args, **kwargs)
        return spy
    for owner in (os, io, builtins):
        monkeypatch.setattr(owner, "open", wrap(getattr(owner, "open")))
    return opened

@contextmanager
def expect(caplog: CapLog, failures: int, b10: int, reason: str = "") -> Iterator[None]:
    before = sync.get_mirror_failure_count(), sync.get_b10_refusal_count()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=sync.__name__):
        yield
    after = sync.get_mirror_failure_count(), sync.get_b10_refusal_count()
    assert (after[0] - before[0], after[1] - before[1]) == (failures, b10)
    messages = [r.getMessage() for r in caplog.records if r.name == sync.__name__]
    assert len(messages) == failures
    for message in messages:
        assert (B10_CODE in message) is bool(b10)
        assert reason in message

def test_code_is_stable() -> None:
    assert B10_CODE == "QUARANTINE_V2_FILE_WRITER_FORBIDDEN"

@process_reasons
@file_writers
def test_process_refusal_precedes_flock(monkeypatch: MP, caplog: CapLog, path: Path, write: Callable[[Path], None], reason: str) -> None:
    digest = store(path, {"other@codex": {"expires_at": NOW + 5, "reason": "quota"}})
    monkeypatch.setattr(sync, "refuse_bound_process", refusing(reason))
    locks = spy_flock(monkeypatch, [])
    with expect(caplog, 1, 1, reason):
        write(path)
    assert locks == []
    assert not path.with_name(path.name + ".lock").exists()
    assert sha(path) == digest

@process_reasons
@memory_writers
def test_process_refusal_blocks_memory(monkeypatch: MP, caplog: CapLog, write: Callable[[FakeCache], None], reason: str) -> None:
    cache = FakeCache()
    monkeypatch.setattr(sync, "refuse_bound_process", refusing(reason))
    with expect(caplog, 1, 1, reason):
        write(cache)
    assert cache.calls == []

@pytest.mark.parametrize("data", [{"_tombstones": {"old@codex": {"deleted_at": 1.0}}}, EXPIRED_BOUND])
@file_writers
def test_bound_store_is_refused_under_lock(monkeypatch: MP, caplog: CapLog, path: Path, write: Callable[[Path], None], data: dict[str, object]) -> None:
    digest = store(path, data)
    locks = spy_flock(monkeypatch, [])
    with expect(caplog, 1, 1):
        write(path)
    assert locks == [FLOCK]
    assert sha(path) == digest

@pytest.mark.parametrize("raw", [b"{broken", b"[]", bytes([255])])
@file_writers
def test_unreadable_store_is_refused(caplog: CapLog, path: Path, write: Callable[[Path], None], raw: bytes) -> None:
    digest = store(path, raw)
    with expect(caplog, 1, 1, "store_unreadable"):
        write(path)
    assert sha(path) == digest
    with pytest.raises(ValueError) as error:
        sync._live_entries(path, NOW)
    assert not isinstance(error.value, SqStoreBoundError)

@pytest.mark.parametrize("via_symlink", [False, True])
@pytest.mark.parametrize("exists", [False, True])
def test_bundle_layout_is_refused_without_opening_health(monkeypatch: MP, caplog: CapLog, tmp_path: Path, via_symlink: bool, exists: bool) -> None:
    directory = tmp_path / "bundle"
    directory.mkdir()
    store(directory / "health.v2.json", {})
    if via_symlink:
        (tmp_path / "link").symlink_to(directory, target_is_directory=True)
        directory = tmp_path / "link"
    cooldowns = directory / "cooldowns.v2.json"
    if exists:
        store(cooldowns, {})
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(cooldowns))
    opened = spy_opens(monkeypatch)
    with expect(caplog, 1, 1, "bundle_layout"):
        mirror()
    assert not [name for name in opened if name.endswith("health.v2.json")]
    assert cooldowns.exists() is exists
    assert not exists or cooldowns.read_bytes() == b"{}"

@pytest.mark.parametrize("data", [None, {}, {"_tombstones": {}}])
def test_unbound_store_is_written_with_one_open_under_lock(monkeypatch: MP, caplog: CapLog, path: Path, data: dict[str, object] | None) -> None:
    if data is not None:
        store(path, data)
    events = spy_flock(monkeypatch, spy_opens(monkeypatch))
    with expect(caplog, 0, 0):
        mirror()
    assert events.count(str(path)) == 1
    assert events.index(FLOCK) < events.index(str(path))
    assert json.loads(path.read_bytes())[SCOPE]["expires_at"] == NOW + 600

def test_consecutive_versioned_writes_pass(caplog: CapLog, path: Path) -> None:
    with expect(caplog, 0, 0):
        mirror(version=1.0)
        mirror(version=2.0)
    assert json.loads(path.read_bytes())[SCOPE]["mirror_version"] == 2.0

def test_shadow_and_legacy_replace_do_not_consult_gate(monkeypatch: MP, caplog: CapLog, path: Path) -> None:
    for name in ("refuse_bound_process", "refuse_bound_store", "refuse_bound_cache"):
        monkeypatch.setattr(sync, name, refusing("unexpected"))
    with expect(caplog, 0, 0):
        mirror(mode="shadow")
        assert not path.exists()
        sync._replace_entries(path, {"legacy": 1})
    assert json.loads(path.read_bytes()) == {"legacy": 1}

@pytest.mark.parametrize("bound", [False, True])
@memory_writers
def test_bound_or_opaque_cache_is_refused(monkeypatch: MP, caplog: CapLog, write: Callable[[FakeCache], None], bound: bool) -> None:
    cache = FakeCache() if bound else OpaqueCache()
    if bound:
        monkeypatch.setattr(sync, "refuse_bound_cache", refusing("bound_cache"))
    with expect(caplog, 1, 1):
        write(cache)
    assert cache.calls == []

def test_clean_memory_cache_is_allowed(monkeypatch: MP, caplog: CapLog) -> None:
    cache, locks = FakeCache(), spy_flock(monkeypatch, [])
    with expect(caplog, 0, 0):
        mirror(cache)
    assert cache.calls == [(SCOPE, 600.0, "quarantine_v2")]
    assert locks == []

def test_fifo_does_not_hang_and_is_ordinary_failure(caplog: CapLog, path: Path) -> None:
    os.mkfifo(path, 0o600)
    worker = threading.Thread(target=mirror, daemon=True)
    with expect(caplog, 1, 0):
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive()
    assert stat.S_ISFIFO(path.lstat().st_mode)

@pytest.mark.parametrize("fault", ["open", "lock"])
def test_io_errors_do_not_count_as_b10(monkeypatch: MP, caplog: CapLog, path: Path, fault: str) -> None:
    digest, real_open = store(path, {}), os.open
    def deny(file: str | Path, flags: int, mode: int = 0o777) -> int:
        if str(file) == str(path):
            raise PermissionError(errno.EACCES, "denied")
        return real_open(file, flags, mode)
    def busy(_fd: int, _operation: int) -> None:
        raise BlockingIOError(errno.EAGAIN, "busy")
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_LOCK_TIMEOUT_S", "0.01")
    with monkeypatch.context() as patch, expect(caplog, 1, 0, "denied" if fault == "open" else "lock busy"):
        patch.setattr(*((os, "open", deny) if fault == "open" else (fcntl, "flock", busy)))
        mirror()
    assert sha(path) == digest

def test_live_entries_admits_raw_data_and_keeps_two_argument_override(monkeypatch: MP, caplog: CapLog, path: Path) -> None:
    seen: list[dict[str, object]] = []
    load = sync._live_entries
    assert load(path, NOW, lambda _p, data: seen.append(dict(data))) == {}
    store(path, EXPIRED_BOUND)
    assert load(path, NOW, lambda _p, data: seen.append(dict(data))) == {}
    assert seen == [{}, EXPIRED_BOUND]
    store(path, {})
    monkeypatch.setattr(sync, "_live_entries", lambda cache_path, now: load(cache_path, now))
    with expect(caplog, 0, 0):
        mirror()
    assert SCOPE in json.loads(path.read_bytes())
