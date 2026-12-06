from __future__ import annotations
import fcntl
import json
import os
import re
import shutil
import stat
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from .contracts import MountSpec
from .selection import TOKEN_REL
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_ALIAS_REL = "../jetski-standalone-oauth-token"
def _private(st: os.stat_result, directory: bool) -> None:
    if not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != (0o700 if directory else 0o600):
        raise ValueError("SLOT_UNSAFE")
    if not directory and st.st_nlink != 1:
        raise ValueError("SLOT_UNSAFE")
def _canonical_slot_path(slot_home: Path) -> Path:
    if len((path := Path(os.path.abspath(slot_home))).parts) >= 2 and path.parts[1] in ("var", "tmp") and os.path.islink(f"/{path.parts[1]}"):
        return Path("/private", *path.parts[1:])
    return path
def _ancestor_safe(fd: int, uid: int) -> None:
    sticky_root = (st := os.fstat(fd)).st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, uid) or ((st.st_mode & 0o022) != 0 and not sticky_root):
        raise ValueError("SLOT_UNSAFE")
def _open_dir_chain(target: Path) -> int:
    cur, uid = -1, os.geteuid()
    try:
        cur = os.open("/", _DIR_FLAGS)
        _ancestor_safe(cur, uid)
        for part in target.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=cur)
            _, cur = os.close(cur), child
            _ancestor_safe(cur, uid)
        _private(os.fstat(cur), True)
        return cur
    except (OSError, ValueError):
        _ = os.close(cur) if cur >= 0 else None
        raise ValueError("SLOT_UNSAFE") from None
def open_slot_dir_chain(slot_home: Path) -> tuple[int, int, int]:
    opened = [_open_dir_chain(_canonical_slot_path(slot_home))]
    try:
        for name in (".gemini", "antigravity-cli"):
            opened.append(os.open(name, _DIR_FLAGS, dir_fd=opened[-1]))
            _private(os.fstat(opened[-1]), True)
        return tuple(opened)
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
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) or len(raw) != after.st_size:
                raise ValueError("SLOT_UNSAFE")
            return raw
        raise ValueError("SLOT_UNSAFE")
    except (OSError, ValueError):
        raise ValueError("SLOT_UNSAFE") from None
def _check_alias(entry: os.DirEntry[str], cur_fd: int) -> None:
    if not entry.is_symlink() or os.readlink(entry.name, dir_fd=cur_fd) != _ALIAS_REL:
        raise ValueError("SLOT_UNSAFE")
def _entry_stat(entry: os.DirEntry[str]) -> os.stat_result | None:
    try:
        return entry.stat(follow_symlinks=False)
    except FileNotFoundError:
        if entry.name.startswith(".slot-publish-"):
            return None
        raise
def _check_entry(entry: os.DirEntry[str], cur_fd: int, seen_alias: bool, top: bool) -> None:
    if (st := _entry_stat(entry)) is None:
        return
    if seen_alias and entry.name == "antigravity-oauth-token":
        _check_alias(entry, cur_fd)
        return
    suspicious = (name := entry.name) != TOKEN_REL[-1] and ("oauth" in name.lower() or "token" in name.lower())
    if stat.S_ISLNK(st.st_mode) or suspicious:
        raise ValueError("SLOT_UNSAFE")
    if stat.S_ISDIR(st.st_mode):
        child = os.open(name, _DIR_FLAGS, dir_fd=cur_fd)
        try:
            _private(os.fstat(child), True)
            _scan_surface(child, top)
        finally:
            os.close(child)
def _scan_surface(fd: int, alias_allowed: bool = False) -> None:
    with os.scandir(fd) as entries:
        for entry in entries:
            top = entry.name == "antigravity-cli" and not alias_allowed
            _check_entry(entry, fd, alias_allowed, top)
def check_alias_surface(gem_fd: int, cli_fd: int) -> None:
    try:
        if os.readlink("antigravity-oauth-token", dir_fd=cli_fd) != _ALIAS_REL:
            raise ValueError("SLOT_UNSAFE")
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
    fds = open_slot_dir_chain(slot_home)
    try:
        check_alias_surface(fds[1], fds[2])
        return (raw := read_token_once(fds[1])), validate_token_bytes(raw)
    finally:
        for fd in fds:
            os.close(fd)
@dataclass(repr=False)
class TokenSnapshot:
    _paths: tuple[Path, Path]
    _lock_fd: int
    snapshot_rw: bool = False
    _refresh: object = None
    @property
    def path(self) -> Path:
        return self._paths[1] / "token"
    def mounts(self, container_home: Path) -> tuple[MountSpec, MountSpec]:
        return (MountSpec(self._paths[0] / ".gemini" / "antigravity-cli", Path(container_home) / ".gemini" / "antigravity-cli", writable=True), MountSpec(self.path, Path(container_home).joinpath(*TOKEN_REL), writable=self.snapshot_rw))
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
            os.close(self._lock_fd)
            self._lock_fd, self._refresh = -1, None
def _sweep_one(path: Path) -> None:
    fd = -1
    try:
        st = os.fstat(fd := os.open(path / ".lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK))
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o022) != 0:
            return
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            os.kill(int(path.name.split("-", 2)[1]), 0)
        except ProcessLookupError:
            shutil.rmtree(path)
    except (OSError, ValueError):
        pass
    finally:
        if fd >= 0:
            os.close(fd)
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
def create_snapshot(slot_home: Path, snapshot_root: Path, *, snapshot_rw: bool | None = None) -> TokenSnapshot:
    raw, parsed = _checked(Path(slot_home))
    root_fd = _open_dir_chain(canon_root := _canonical_slot_path(Path(snapshot_root)))
    try:
        sweep_stale(canon_root)
        os.mkdir(snap_name := f"snap-{os.getpid()}-{os.urandom(6).hex()}", 0o700, dir_fd=root_fd)
        snap_fd = os.open(snap_name, _DIR_FLAGS, dir_fd=root_fd)
        try:
            lock_fd = _write_snapshot_files(snap_fd, raw)
        except BaseException:
            shutil.rmtree(canon_root / snap_name, ignore_errors=True)
            raise
        finally:
            os.close(snap_fd)
    finally:
        os.close(root_fd)
    return TokenSnapshot((_canonical_slot_path(Path(slot_home)), canon_root / snap_name), lock_fd, os.environ.get("AGY_DOCKER_TOKEN_SNAPSHOT_RW") == "1" if snapshot_rw is None else snapshot_rw, parsed.get("refresh_token"))
def _slot_home(cfg: object, slot: str) -> Path:
    if slot in (".", "..") or re.fullmatch(r"[A-Za-z0-9._-]{1,32}", slot) is None:
        raise ValueError("SLOT_UNSAFE")
    return Path(getattr(cfg, "slot_homes")[slot]) if slot in getattr(cfg, "slot_homes", ()) else Path(getattr(cfg, "slots_root", getattr(cfg, "slots_dir", None))) / slot
def check_slot(cfg: object, slot: str) -> None:
    _checked(_slot_home(cfg, slot))
def prepare(cfg: object, slot: str) -> TokenSnapshot:
    return create_snapshot(_slot_home(cfg, slot), Path(getattr(cfg, "snapshot_root")))
