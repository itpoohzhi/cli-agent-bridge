"""FP05 native leases, snapshots, atomic replacement, and native locks."""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import secrets
import socket
import stat
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast


class MutationGateError(RuntimeError):
    pass


class ActiveLeaseError(MutationGateError):
    pass


class QuiescenceViolationError(MutationGateError):
    pass


class RollbackError(MutationGateError):
    pass


@dataclass(frozen=True, slots=True)
class FileBaseline:
    path: Path
    st_ino: int
    st_size: int
    st_mtime_ns: int
    mode: int
    uid: int
    gid: int
    sha256: str


@dataclass(frozen=True, slots=True)
class LeaseMetadata:
    lease_id: str
    actor: str
    session_id: str
    operation: str
    pid: int
    host: str
    targets: tuple[str, ...]
    backup_dir: str
    acquired_at_utc: str
    ttl_s: float
    expires_at_utc: str


@dataclass(frozen=True, slots=True)
class LeaseHandle:
    path: Path
    metadata: LeaseMetadata
    acquired_mono_ns: int
    stale_recovered: bool


@dataclass(slots=True)
class NativeLockBundle:
    fds: tuple[tuple[Path, int], ...]

    def release_all(self) -> None:
        for _path, fd in reversed(self.fds):
            try:
                os.close(fd)  # Closing the descriptor also releases its flock.
            except OSError:
                pass
        self.fds = ()


def _read_lease(path: Path) -> dict[str, object]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ActiveLeaseError("lease must be a regular file")
        data: object = json.load(stream)
    if not isinstance(data, dict):
        raise ActiveLeaseError("lease must be an object")
    return cast(dict[str, object], data)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        if exc.errno != errno.EPERM:
            raise
    return True


@contextmanager
def _coordination_lock(path: Path) -> Iterator[None]:
    lock = path.with_name(f".{path.name}.coord.lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ActiveLeaseError("coordination lock must be regular")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # Persistent inode: never unlink the coordination lock.


def _recover_stale(path: Path, now: datetime, alive: Callable[[int], bool]) -> bool:
    try:
        original = path.lstat()
    except FileNotFoundError:
        return False
    try:
        data = _read_lease(path)
    except (OSError, ValueError) as exc:
        raise ActiveLeaseError("cannot inspect existing lease") from exc
    if data.get("host") != socket.gethostname():
        raise ActiveLeaseError("existing lease belongs to another host")
    pid, expiry, lease_id = data.get("pid"), data.get("expires_at_utc"), data.get("lease_id")
    if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
            or not isinstance(expiry, str) or not isinstance(lease_id, str) or not lease_id):
        raise ActiveLeaseError("malformed existing lease")
    try:
        expires = datetime.fromisoformat(expiry)
        if expires.tzinfo is None or expires > now or alive(pid):
            raise ActiveLeaseError("existing lease is active")
    except ValueError as exc:
        raise ActiveLeaseError("malformed lease expiry") from exc
    try:
        current = path.lstat()
        if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
            raise ActiveLeaseError("lease changed during stale recovery")
        if _read_lease(path).get("lease_id") != lease_id:
            raise ActiveLeaseError("lease changed during stale recovery")
        path.unlink()
    except FileNotFoundError as exc:
        raise ActiveLeaseError("lease vanished during stale recovery") from exc
    return True


def snapshot_regular_file(path: Path) -> FileBaseline:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise MutationGateError(f"not a regular file: {path}")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        end = os.fstat(stream.fileno())
        def identity(value: os.stat_result) -> tuple[int, ...]:
            return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns,
                    value.st_ctime_ns, value.st_mode, value.st_uid, value.st_gid)
        if identity(st) != identity(end) or identity(path.lstat()) != identity(end):
            raise QuiescenceViolationError(f"file drift while snapshotting: {path}")
    return FileBaseline(path, st.st_ino, st.st_size, st.st_mtime_ns, st.st_mode,
                        st.st_uid, st.st_gid, digest)


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def atomic_replace_bytes(target: Path, payload: bytes, mode: int) -> None:
    dir_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    tmp_name = f".tmp-{secrets.token_hex(16)}"
    try:
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=dir_fd)
        try:
            _write_all(fd, payload)
            os.fchmod(fd, stat.S_IMODE(mode))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        finally:
            os.close(dir_fd)


def acquire_lease(
    lease_path: Path, *, actor: str, session_id: str, operation: str,
    targets: Sequence[Path], backup_dir: Path, ttl_s: float,
    now_utc: datetime | None = None, pid_alive_fn: Callable[[int], bool] | None = None,
) -> LeaseHandle:
    if not math.isfinite(ttl_s) or ttl_s <= 0:
        raise ValueError("ttl_s must be finite and positive")
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    with _coordination_lock(lease_path):
        stale = _recover_stale(lease_path, now, pid_alive_fn or _pid_alive)
        return _create_lease(lease_path, actor, session_id, operation, targets, backup_dir, ttl_s, now, stale)


def _create_lease(lease_path: Path, actor: str, session_id: str, operation: str,
                  targets: Sequence[Path], backup_dir: Path, ttl_s: float,
                  now: datetime, stale: bool) -> LeaseHandle:
    metadata = LeaseMetadata(
        secrets.token_hex(16), actor, session_id, operation, os.getpid(), socket.gethostname(),
        tuple(map(str, targets)), str(backup_dir), now.isoformat(), ttl_s,
        (now + timedelta(seconds=ttl_s)).isoformat(),
    )
    try:
        fd = os.open(lease_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError as exc:
        raise ActiveLeaseError("lease already exists") from exc
    try:
        os.fchmod(fd, 0o600)
        _write_all(fd, json.dumps(asdict(metadata), sort_keys=True).encode())
        os.fsync(fd)
    except BaseException:
        if lease_path.lstat().st_ino == os.fstat(fd).st_ino:
            lease_path.unlink()
        raise
    finally:
        os.close(fd)
    return LeaseHandle(lease_path, metadata, time.monotonic_ns(), stale)


def release_lease(handle: LeaseHandle) -> bool:
    try:
        with _coordination_lock(handle.path):
            original = handle.path.lstat()
            if _read_lease(handle.path).get("lease_id") != handle.metadata.lease_id:
                return False
            current = handle.path.lstat()
            if (original.st_dev, original.st_ino) != (current.st_dev, current.st_ino):
                return False
            handle.path.unlink()
    except (OSError, ValueError, MutationGateError):
        return False
    return True


def _wait_flock(path: Path, fd: int, deadline: float, poll_s: float) -> None:
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ActiveLeaseError(f"native lock busy: {path}") from exc
            time.sleep(min(poll_s, remaining))


def acquire_native_flocks(
    lock_paths: Sequence[Path], *, wait_s: float, poll_s: float,
) -> NativeLockBundle:
    if not math.isfinite(wait_s) or wait_s < 0 or not math.isfinite(poll_s) or poll_s <= 0:
        raise ValueError("finite wait_s >= 0 and poll_s > 0 required")
    opened: list[tuple[Path, int]] = []
    deadline = time.monotonic() + wait_s
    try:
        for path in sorted(set(lock_paths)):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            opened.append((path, fd))
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise MutationGateError(f"not a regular lock: {path}")
            _wait_flock(path, fd, deadline, poll_s)
        return NativeLockBundle(tuple(opened))
    except BaseException:
        NativeLockBundle(tuple(opened)).release_all()
        raise
