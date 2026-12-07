from __future__ import annotations

import errno
import fcntl
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from .contracts import RuntimeStateConfig, RuntimeStateLayout
from .fd_walk import (
    DIRECTORY_FLAGS,
    DirStamp,
    close_fds,
    open_verified_dir,
    verify_directory,
)


@dataclass(slots=True)
class RuntimeStateLease:
    _fds: list[int]
    layout: RuntimeStateLayout
    stamps: dict[str, DirStamp]

    def release(self) -> None:
        close_fds(self._fds)

    def __enter__(self) -> RuntimeStateLease:
        return self

    def __exit__(self, *args: object) -> None:
        self.release()


def _configured_root(layout: RuntimeStateLayout) -> Path:
    # The supplied layout contract carries root and enabled-state projection,
    # while layouts with an attached config can expose those directly.
    config = cast(RuntimeStateConfig | None, getattr(layout, "config", None))
    enabled = config.enabled if config is not None else bool(layout.layout_digest)
    if not enabled:
        raise ValueError("Runtime state is disabled")
    root = config.root if config is not None else layout.root
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("Runtime state root must be absolute without '..'")
    return root


def _open_child(
    parent_fd: int,
    path: Path,
    fds: list[int],
    stamps: dict[str, DirStamp],
) -> int:
    try:
        fd = os.open(path.name, DIRECTORY_FLAGS, dir_fd=parent_fd)
    except OSError as error:
        if error.errno != errno.ENOENT:
            raise
        try:
            os.mkdir(path.name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        fd = os.open(path.name, DIRECTORY_FLAGS, dir_fd=parent_fd)
    fds.append(fd)
    stamps[str(path)] = verify_directory(fd, path)
    return fd


def _require_private(fd: int) -> None:
    metadata = os.fstat(fd)
    if metadata.st_uid != os.getuid():
        raise PermissionError("Runtime state directory has a different owner")
    if stat.S_IMODE(metadata.st_mode) != 0o700:
        raise PermissionError("Runtime state directories must have mode 0700")


def _open_root(
    root: Path, fds: list[int], stamps: dict[str, DirStamp]
) -> int:
    fd = os.open("/", DIRECTORY_FLAGS)
    fds.append(fd)
    current = Path("/")
    stamps[str(current)] = verify_directory(fd, current)
    for part in root.parts[1:]:
        current /= part
        fd = _open_child(fd, current, fds, stamps)
    _require_private(fd)
    return fd


def _open_generation(
    layout: RuntimeStateLayout,
    root: Path,
    fds: list[int],
    stamps: dict[str, DirStamp],
    private_paths: set[str],
) -> int:
    fd = _open_root(root, fds, stamps)
    current = root
    private_paths.add(str(current))
    for part in ("v1", layout.identity.safe_slot, layout.identity.safe_generation):
        current /= part
        fd = _open_child(fd, current, fds, stamps)
        _require_private(fd)
        private_paths.add(str(current))
    for leaf in ("conversations", "brain", "implicit"):
        path = current / leaf
        leaf_fd = _open_child(fd, path, fds, stamps)
        _require_private(leaf_fd)
        private_paths.add(str(path))
    return fd


def _open_lock(gen_fd: int, fds: list[int]) -> int:
    fd = os.open(
        ".lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
        dir_fd=gen_fd,
    )
    fds.append(fd)
    metadata = os.fstat(fd)
    if not stat.S_ISREG(metadata.st_mode):
        raise PermissionError("Runtime state lock must be a regular file")
    if metadata.st_uid != os.getuid() or metadata.st_nlink != 1:
        raise PermissionError("Runtime state lock owner or link count is invalid")
    if metadata.st_mode & 0o077:
        raise PermissionError("Runtime state lock grants group/world access")
    os.fchmod(fd, 0o600)
    return fd


def _reverify(stamps: dict[str, DirStamp], private_paths: set[str]) -> None:
    for name, expected in stamps.items():
        with open_verified_dir(Path(name)) as chain:
            if chain.stamps[-1] != expected:
                raise PermissionError(f"Runtime state directory changed: {name}")
            if name in private_paths:
                _require_private(chain.dir_fd)


def _verify_lock_identity(gen_fd: int, lock_fd: int) -> None:
    opened = os.fstat(lock_fd)
    named = os.stat(".lock", dir_fd=gen_fd, follow_symlinks=False)
    if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
        raise PermissionError("Runtime state lock changed")
    if opened.st_nlink != 1 or stat.S_IMODE(opened.st_mode) != 0o600:
        raise PermissionError("Runtime state lock metadata changed")


def acquire_runtime_state_lease(
    layout: RuntimeStateLayout, *, blocking: bool = True
) -> RuntimeStateLease:
    root = _configured_root(layout)
    fds: list[int] = []
    stamps: dict[str, DirStamp] = {}
    private_paths: set[str] = set()
    try:
        gen_fd = _open_generation(layout, root, fds, stamps, private_paths)
        lock_fd = _open_lock(gen_fd, fds)
        operation = fcntl.LOCK_EX
        if not blocking:
            operation |= fcntl.LOCK_NB
        fcntl.flock(lock_fd, operation)
        _reverify(stamps, private_paths)
        _verify_lock_identity(gen_fd, lock_fd)
        return RuntimeStateLease(fds, layout, stamps)
    except BaseException:
        close_fds(fds)
        raise
