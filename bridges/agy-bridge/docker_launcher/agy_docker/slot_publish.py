"""Publish validated JSON atomically under the account-switch owner lock."""
import argparse
from contextlib import ExitStack
import fcntl
import json
import math
import os
from pathlib import Path
import stat
import time

class PublishError(Exception):
    """Carry a safe process exit status."""
    def __init__(self, status: int) -> None:
        super().__init__()
        self.status = status

class QuietParser(argparse.ArgumentParser):
    """Reject invalid arguments without disclosing supplied paths."""
    def error(self, message: str) -> None:
        self.exit(2, "invalid arguments\n")

def owned_fd(stack: ExitStack, name: str, flags: int,
             parent: int = -1, mode: int = 0o600) -> int:
    fd = (os.open(name, flags, mode) if parent == -1
          else os.open(name, flags, mode, dir_fd=parent))
    stack.callback(os.close, fd)
    return fd

def check_directory(fd: int) -> None:
    info = os.fstat(fd)
    if (not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022):
        raise PublishError(74)

def absolute_path(path: Path) -> Path:
    if ".." in path.parts:
        raise PublishError(74)
    return path if path.is_absolute() else Path.cwd() / path

def _canonical_path(path: Path) -> Path:
    if len(path.parts) >= 2 and path.parts[1] in ("var", "tmp") and os.path.islink(f"/{path.parts[1]}"):
        return Path("/private", *path.parts[1:])
    return path


def _ancestor_safe(fd: int, uid: int) -> bool:
    info = os.fstat(fd)
    sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid not in (0, uid)
        or ((info.st_mode & 0o022) != 0 and not sticky_root)
    ):
        raise PublishError(74)
    return info.st_uid == uid


def directory_fd(stack: ExitStack, path: Path) -> int:
    path = _canonical_path(absolute_path(path))
    uid = os.getuid()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = owned_fd(stack, path.anchor, flags)
    seen_owner = _ancestor_safe(fd, uid)
    for name in path.parts[1:]:
        fd = owned_fd(stack, name, flags, fd)
        seen_owner = _ancestor_safe(fd, uid) or seen_owner
    if not seen_owner:
        raise PublishError(74)
    check_directory(fd)
    return fd

def parent_fd(stack: ExitStack, path: Path) -> tuple:
    path = absolute_path(path)
    if not path.name:
        raise PublishError(74)
    return directory_fd(stack, path.parent), path.name

def _lock_timeout_s() -> float:
    try:
        timeout = float(os.environ.get("AGY_SLOT_PUBLISH_LOCK_TIMEOUT_S", "30.0"))
    except ValueError:
        raise PublishError(74) from None
    if not math.isfinite(timeout) or timeout < 0:
        raise PublishError(74)
    return timeout

def acquire_lock(stack: ExitStack, state: Path) -> None:
    parent = directory_fd(stack, state)
    fd = owned_fd(stack, ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, parent)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise PublishError(74)
    deadline = time.monotonic() + _lock_timeout_s()
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PublishError(75) from None
            time.sleep(min(0.05, remaining))

def _validate_json(data: bytes, kind: str) -> bytes:
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise PublishError(65) from None
    if not isinstance(value, dict) or (kind == "token" and not value):
        raise PublishError(65)
    return data

def read_source(stack: ExitStack, source: Path, kind: str) -> bytes:
    parent, name = parent_fd(stack, source)
    fd = owned_fd(stack, name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, parent)
    info = os.fstat(fd)
    forbidden = 0o077 if kind == "token" else 0o022
    if (not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & forbidden):
        raise PublishError(74)
    if not 0 < info.st_size <= 65536:
        raise PublishError(65)
    data = b""
    while len(data) <= 65536:
        chunk = os.read(fd, 65537 - len(data))
        if not chunk:
            break
        data += chunk
    if not 0 < len(data) <= 65536:
        raise PublishError(65)
    return _validate_json(data, kind)

def write_all(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        count = os.write(fd, remaining)
        if count <= 0:
            raise PublishError(74)
        remaining = remaining[count:]
    os.fsync(fd)

def publish(stack: ExitStack, destination: Path, data: bytes) -> None:
    parent, name = parent_fd(stack, destination)
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode):
            raise PublishError(74)
    temporary = ".slot-publish-" + os.urandom(16).hex()
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=parent)
    try:
        try:
            write_all(fd, data)
        finally:
            os.close(fd)
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass

def main() -> int:
    parser = QuietParser(allow_abbrev=False)
    parser.add_argument("--src", required=True)
    parser.add_argument("--dst", required=True)
    parser.add_argument("--kind", choices=("token", "settings"), default="token")
    arguments = parser.parse_args()
    try:
        state = Path(os.environ.get("ANTIGRAVITY_ACCOUNT_SWITCH_STATE_DIR")
                     or (Path.home() / ".config/antigravity-account-switch"))
        with ExitStack() as stack:
            acquire_lock(stack, state)
            data = read_source(stack, Path(arguments.src), arguments.kind)
            publish(stack, Path(arguments.dst), data)
    except PublishError as error:
        return error.status
    except (OSError, ValueError, RuntimeError, OverflowError):
        return 74
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
