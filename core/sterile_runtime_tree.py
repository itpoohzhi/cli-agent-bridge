from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_DIRTY = "zero_canon_dirty_home"


def _safe_directory(fd: int, uid: int, *, private: bool = False) -> bool:
    """Check the opened directory's owner and permissions."""
    info = os.fstat(fd)
    forbidden = 0o077 if private else 0o022
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == uid
        and not (stat.S_IMODE(info.st_mode) & forbidden)
    )


def _exact_contents(fd: int, expected: str | None) -> bool:
    """Inspect at most two entries without following any entry."""
    with os.scandir(fd) as entries:
        first = next(entries, None)
        if expected is None:
            return first is None
        return (
            first is not None
            and first.name == expected
            and next(entries, None) is None
        )


@contextmanager
def _directory(name: str | Path, parent_fd: int | None = None) -> Iterator[int]:
    """Open one directory without following its final component."""
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def _verify_chain(plugins_fd: int, uid: int) -> tuple[bool, str]:
    """Validate the three required runtime directories."""
    if not _safe_directory(plugins_fd, uid):
        return False, _DIRTY
    if not _exact_contents(plugins_fd, "data"):
        return False, _DIRTY

    with _directory("data", plugins_fd) as data_fd:
        if not _safe_directory(data_fd, uid):
            return False, _DIRTY
        if not _exact_contents(data_fd, "security-scan"):
            return False, _DIRTY
        with _directory("security-scan", data_fd) as scan_fd:
            if not _safe_directory(scan_fd, uid):
                return False, _DIRTY
            if not _exact_contents(scan_fd, None):
                return False, _DIRTY
    return True, "ok"


def _verify_plugins(qoder_fd: int, uid: int) -> tuple[bool, str]:
    """Distinguish an absent plugins entry from an invalid chain."""
    try:
        plugins_fd = os.open("plugins", _DIR_FLAGS, dir_fd=qoder_fd)
    except FileNotFoundError:
        return True, "absent"

    try:
        return _verify_chain(plugins_fd, uid)
    finally:
        os.close(plugins_fd)


def verify_qoder_runtime_plugins_tree(
    qoder_dir: Path, *, expected_uid: int | None = None
) -> tuple[bool, str]:
    """Verify a private .qoder and its bounded, sterile plugins chain."""
    uid = os.getuid() if expected_uid is None else expected_uid
    try:
        info = qoder_dir.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != uid
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            return False, _DIRTY

        with _directory(qoder_dir) as qoder_fd:
            if not _safe_directory(qoder_fd, uid, private=True):
                return False, _DIRTY
            return _verify_plugins(qoder_fd, uid)
    except OSError as error:
        if error.errno in {errno.ENOTDIR, errno.ELOOP}:
            return False, _DIRTY
        return False, _DIRTY
