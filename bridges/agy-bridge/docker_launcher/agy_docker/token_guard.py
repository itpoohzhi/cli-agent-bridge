from __future__ import annotations
import fcntl
import json
import os
import re
import shutil
import stat
import sys
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from .contracts import MountSpec
from .selection import TOKEN_REL
from .token_guard_runtime import RUNTIME_DIRS, check_cli_log, scan_runtime_dir
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_ALIAS_REL = "../jetski-standalone-oauth-token"
def _require(ok: bool, message: str = "SLOT_UNSAFE") -> None:
    if not ok:
        raise ValueError(message)
def _private(st: os.stat_result, directory: bool) -> None:
    _require((stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)) and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == (0o700 if directory else 0o600))
    _require(directory or st.st_nlink == 1)
def _canonical_slot_path(slot_home: Path) -> Path:
    path = Path(os.path.abspath(slot_home))
    return Path("/private", *path.parts[1:]) if len(path.parts) >= 2 and path.parts[1] in ("var", "tmp") and os.path.islink(f"/{path.parts[1]}") else path
def _open_dir_chain(target: Path) -> int:
    cur, uid = -1, os.geteuid()
    try:
        for part in ("/", *target.parts[1:]):
            child = os.open(part, _DIR_FLAGS, dir_fd=cur)
            _, cur = cur >= 0 and os.close(cur), child
            sticky_root = (st := os.fstat(cur)).st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)
            _require(stat.S_ISDIR(st.st_mode) and st.st_uid in (0, uid) and ((st.st_mode & 0o022) == 0 or sticky_root))
        _private(os.fstat(cur), True)
        return cur
    except (OSError, ValueError):
        with suppress(OSError):
            os.close(cur)
        raise ValueError("SLOT_UNSAFE") from None
def open_slot_dir_chain(slot_home: Path) -> tuple[int, int, int]:
    opened = [_open_dir_chain(_canonical_slot_path(slot_home))]
    try:
        for name in (".gemini", "antigravity-cli"):
            opened.append(os.open(name, _DIR_FLAGS, dir_fd=opened[-1]))
            _private(os.fstat(opened[-1]), True)
        return opened[0], opened[1], opened[2]
    except (OSError, ValueError):
        _ = [os.close(fd) for fd in opened]
        raise ValueError("SLOT_UNSAFE") from None
def read_token_once(gem_fd: int) -> bytes:
    try:
        for _ in range(3):
            with os.fdopen(os.open(TOKEN_REL[-1], _FILE_FLAGS, dir_fd=gem_fd), "rb") as handle:
                if (before := os.fstat(handle.fileno())).st_nlink == 0:
                    continue
                _private(before, False)
                raw, after = handle.read(), os.fstat(handle.fileno())
            _require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) and len(raw) == after.st_size)
            return raw
        raise ValueError("SLOT_UNSAFE")
    except (OSError, ValueError):
        raise ValueError("SLOT_UNSAFE") from None
def _runtime_artifact(entry: os.DirEntry[str], cur_fd: int, seen_alias: bool, st: os.stat_result) -> bool:
    if not seen_alias and entry.name in (TOKEN_REL[-1], "jetski-standalone-oauth-token.bak"):
        _private(st, False)
        return True
    return seen_alias and entry.name == "cli.log" and stat.S_ISLNK(st.st_mode) and check_cli_log(cur_fd, _DIR_FLAGS) is None
def _entry_stat(entry: os.DirEntry[str]) -> os.stat_result | None:
    try:
        return entry.stat(follow_symlinks=False)
    except FileNotFoundError:
        if entry.name.startswith(".slot-publish-"):
            return None
        raise
def _check_alias(entry: os.DirEntry[str], cur_fd: int) -> None:
    _require(entry.is_symlink() and os.readlink(entry.name, dir_fd=cur_fd) == _ALIAS_REL)
def _check_entry(entry: os.DirEntry[str], cur_fd: int, seen_alias: bool, top: bool) -> None:
    if (st := _entry_stat(entry)) is None:
        return
    if seen_alias and entry.name == "antigravity-oauth-token":
        _check_alias(entry, cur_fd)
        return
    if _runtime_artifact(entry, cur_fd, seen_alias, st):
        return
    _require(not (stat.S_ISLNK(st.st_mode) or "oauth" in entry.name.lower() or "token" in entry.name.lower()))
    if stat.S_ISDIR(st.st_mode):
        _check_directory(entry.name, cur_fd, top, st)
def _check_directory(name: str, cur_fd: int, top: bool, st: os.stat_result) -> None:
    if name in RUNTIME_DIRS:
        _require(st.st_uid == os.getuid() and (st.st_mode & 0o022) == 0)
        child = os.open(name, _DIR_FLAGS, dir_fd=cur_fd)
        try:
            cst = os.fstat(child)
            _require(cst.st_uid == os.getuid() and (cst.st_mode & 0o022) == 0)
            scan_runtime_dir(child, _DIR_FLAGS)
        finally:
            os.close(child)
    else:
        with ExitStack() as stack:
            _ = stack.callback(os.close, child := os.open(name, _DIR_FLAGS, dir_fd=cur_fd))
            _private(os.fstat(child), True)
            _scan_surface(child, top)
def _scan_surface(fd: int, alias_allowed: bool = False) -> None:
    with os.scandir(fd) as entries:
        for entry in entries:
            _check_entry(entry, fd, alias_allowed, entry.name == "antigravity-cli" and not alias_allowed)
def check_alias_surface(gem_fd: int, cli_fd: int) -> None:
    try:
        _require(os.readlink("antigravity-oauth-token", dir_fd=cli_fd) == _ALIAS_REL)
        _scan_surface(gem_fd)
    except (OSError, ValueError):
        raise ValueError("SLOT_UNSAFE") from None
def validate_token_bytes(raw: bytes) -> dict[str, object]:
    try:
        if not isinstance(parsed := json.loads(raw.decode("utf-8")), dict):
            raise ValueError
        return parsed
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("CORRUPT_SLOT_TOKEN") from None
def _checked(slot_home: Path) -> tuple[bytes, dict[str, object]]:
    with ExitStack() as stack:
        fds = open_slot_dir_chain(slot_home)
        _ = [stack.callback(os.close, fd) for fd in reversed(fds)]
        check_alias_surface(fds[1], fds[2])
        return (raw := read_token_once(fds[1])), validate_token_bytes(raw)
@dataclass(repr=False)
class TokenSnapshot:
    _paths: tuple[Path, Path]
    _lock_fd: int
    snapshot_rw: bool = False
    _refresh: object = None
    @property
    def path(self) -> Path:
        return self._paths[1] / "token"
    def mounts(self, container_home: Path | str) -> tuple[MountSpec, ...]:
        return (MountSpec(self.path, Path(container_home).joinpath(*TOKEN_REL), writable=self.snapshot_rw),)
    def cleanup(self) -> None:
        if self._lock_fd < 0:
            return
        try:
            if self.snapshot_rw:
                with suppress(OSError, ValueError):
                    if validate_token_bytes(self.path.read_bytes()).get("refresh_token") != self._refresh:
                        print("SNAPSHOT_REFRESH_ROTATED", file=sys.stderr)
            shutil.rmtree(self._paths[1])
        finally:
            _, self._lock_fd, self._refresh = os.close(self._lock_fd), -1, None
def _sweep_one(path: Path) -> None:
    with suppress(OSError, ValueError), ExitStack() as stack:
        _ = stack.callback(os.close, fd := os.open(path / ".lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK))
        if not stat.S_ISREG((st := os.fstat(fd)).st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o022) != 0:
            return
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            os.kill(int(path.name.split("-", 2)[1]), 0)
        except ProcessLookupError:
            shutil.rmtree(path)
def sweep_stale(snapshot_root: Path) -> None:
    for path in Path(snapshot_root).iterdir():
        if re.fullmatch(r"snap-([1-9][0-9]*)-.+", path.name) is not None and not path.is_symlink() and path.is_dir():
            _sweep_one(path)
def _write_snapshot_files(snap_fd: int, raw: bytes) -> int:
    lock_fd = -1
    try:
        lock_fd = os.open(".lock", os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR, 0o600, dir_fd=snap_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        with os.fdopen(os.open("token", os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=snap_fd), "wb") as handle:
            _ = os.fchmod(handle.fileno(), 0o600), handle.write(raw), handle.flush(), os.fsync(handle.fileno())
    except BaseException:
        _ = os.close(lock_fd) if lock_fd >= 0 else None
        raise
    return lock_fd
def create_snapshot(slot_home: Path, snapshot_root: Path, *, snapshot_rw: bool | None = None, sanitize_fn: Callable[[bytes], bytes] | None = None) -> TokenSnapshot:
    raw, parsed = _checked(Path(slot_home))
    payload = sanitize_fn(raw) if sanitize_fn is not None else raw
    with ExitStack() as stack:
        _ = stack.callback(os.close, root_fd := _open_dir_chain(canon_root := _canonical_slot_path(Path(snapshot_root))))
        sweep_stale(canon_root)
        os.mkdir(snap_name := f"snap-{os.getpid()}-{os.urandom(6).hex()}", 0o700, dir_fd=root_fd)
        _ = stack.callback(os.close, snap_fd := os.open(snap_name, _DIR_FLAGS, dir_fd=root_fd))
        try:
            lock_fd = _write_snapshot_files(snap_fd, payload)
        except BaseException:
            shutil.rmtree(canon_root / snap_name, ignore_errors=True)
            raise
    return TokenSnapshot((_canonical_slot_path(Path(slot_home)), canon_root / snap_name), lock_fd, os.environ.get("AGY_DOCKER_TOKEN_SNAPSHOT_RW") == "1" if snapshot_rw is None else snapshot_rw, parsed.get("refresh_token"))
def _slot_home(cfg: object, slot: str) -> Path:
    _require(slot not in (".", "..") and re.fullmatch(r"[A-Za-z0-9._-]{1,32}", slot) is not None)
    return Path(getattr(cfg, "slot_homes")[slot]) if slot in getattr(cfg, "slot_homes", ()) else Path(getattr(cfg, "slots_root", getattr(cfg, "slots_dir", None))) / slot
def check_slot(cfg: object, slot: str) -> None:
    _ = _checked(_slot_home(cfg, slot))
def prepare(cfg: object, slot: str) -> TokenSnapshot:
    return create_snapshot(_slot_home(cfg, slot), Path(getattr(cfg, "snapshot_root")))
