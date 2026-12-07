from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path
from typing import Final

RUNTIME_DIRS: Final[frozenset[str]] = frozenset({
    "config", "brain", "builtin", "cache", "conversations",
    "crashes", "implicit", "log", "presence",
})


def _check_owner(st: os.stat_result) -> None:
    if st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise ValueError("SLOT_UNSAFE")


def _check_log_leaf(st: os.stat_result) -> None:
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError("SLOT_UNSAFE")
    _check_owner(st)


def check_cli_log(cur_fd: int, dir_flags: int) -> None:
    try:
        target = os.readlink("cli.log", dir_fd=cur_fd)
        if not target.startswith("log/"):
            raise ValueError("SLOT_UNSAFE")
        leaf = target[4:]
        if not leaf or "/" in leaf or leaf in (".", ".."):
            raise ValueError("SLOT_UNSAFE")
        log_fd = os.open("log", dir_flags, dir_fd=cur_fd)
        try:
            log_st = os.fstat(log_fd)
            _check_owner(log_st)
            leaf_st = os.lstat(leaf, dir_fd=log_fd)
            _check_log_leaf(leaf_st)
        finally:
            os.close(log_fd)
    except (OSError, ValueError):
        raise ValueError("SLOT_UNSAFE") from None


def _scan_child_dir(fd: int, name: str, dir_flags: int) -> None:
    """Open and recurse into a subdir; a vanished entry is skipped (SQLite churn)."""
    try:
        child = os.open(name, dir_flags, dir_fd=fd)
    except FileNotFoundError:
        return
    except OSError:
        raise ValueError("SLOT_UNSAFE") from None
    try:
        cst = os.fstat(child)
        _check_owner(cst)
        if not stat.S_ISDIR(cst.st_mode):
            raise ValueError("SLOT_UNSAFE")
        scan_runtime_dir(child, dir_flags)
    finally:
        os.close(child)


def scan_runtime_dir(fd: int, dir_flags: int) -> None:
    with os.scandir(fd) as entries:
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                raise ValueError("SLOT_UNSAFE") from None
            name = entry.name.lower()
            if stat.S_ISLNK(st.st_mode) or "oauth" in name or "token" in name:
                raise ValueError("SLOT_UNSAFE")
            if stat.S_ISDIR(st.st_mode):
                _check_owner(st)
                _scan_child_dir(fd, entry.name, dir_flags)
            elif stat.S_ISREG(st.st_mode):
                _check_owner(st)
            else:
                raise ValueError("SLOT_UNSAFE")


def _check_real_dir(path: Path) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError("SLOT_UNSAFE")
    _check_owner(st)


def _ensure_dir(path: Path) -> None:
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    _check_real_dir(path)


def _scan_dir_path(path: Path) -> None:
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path, dir_flags)
    try:
        scan_runtime_dir(fd, dir_flags)
    finally:
        os.close(fd)


def prepare_persistent_runtime_dirs(slot_home: Path, conv_dir: Path, brain_dir: Path) -> None:
    """Create/verify persistent conversations/brain dirs, then scan their content.

    The flock is held only while creating/verifying the directories and is
    released before the (potentially long) history scan and before the
    container runs, so parallel launches do not serialize on the full scan.
    """
    gem = slot_home / ".gemini"
    cli = gem / "antigravity-cli"
    if conv_dir != cli / "conversations" or brain_dir != cli / "brain":
        raise ValueError("SLOT_UNSAFE")
    _check_real_dir(slot_home)
    _ensure_dir(gem)
    lock_fd = os.open(gem / ".runtime-dirs.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            for directory in (cli, conv_dir, brain_dir):
                _ensure_dir(directory)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)
    for directory in (conv_dir, brain_dir):
        _scan_dir_path(directory)
