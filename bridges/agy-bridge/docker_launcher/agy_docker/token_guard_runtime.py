from __future__ import annotations

import os
import stat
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


def scan_runtime_dir(fd: int, dir_flags: int) -> None:
    with os.scandir(fd) as entries:
        for entry in entries:
            st = entry.stat(follow_symlinks=False)
            name = entry.name.lower()
            if stat.S_ISLNK(st.st_mode) or "oauth" in name or "token" in name:
                raise ValueError("SLOT_UNSAFE")
            if stat.S_ISDIR(st.st_mode):
                _check_owner(st)
                child = os.open(entry.name, dir_flags, dir_fd=fd)
                try:
                    cst = os.fstat(child)
                    _check_owner(cst)
                    if not stat.S_ISDIR(cst.st_mode):
                        raise ValueError("SLOT_UNSAFE")
                    scan_runtime_dir(child, dir_flags)
                finally:
                    os.close(child)
            elif stat.S_ISREG(st.st_mode):
                _check_owner(st)
            else:
                raise ValueError("SLOT_UNSAFE")
