from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True, slots=True)
class DirStamp:
    dev: int
    ino: int


def close_fds(fds: list[int]) -> None:
    while fds:
        try:
            os.close(fds.pop())
        except OSError:
            pass


def verify_directory(fd: int, path: Path) -> DirStamp:
    metadata = os.fstat(fd)
    if not stat.S_ISDIR(metadata.st_mode):
        raise PermissionError(f"Not a directory: {path}")
    uid = os.getuid()
    home_parts = Path.home().parts
    below_home = path.parts[: len(home_parts)] == home_parts
    allowed_owners = (uid,) if below_home else (0, uid)
    if metadata.st_uid not in allowed_owners:
        raise PermissionError(f"Untrusted directory owner: {path}")
    root_sticky = metadata.st_uid == 0 and bool(metadata.st_mode & stat.S_ISVTX)
    if metadata.st_mode & 0o022 and (below_home or not root_sticky):
        raise PermissionError(f"Group/world writable directory: {path}")
    return DirStamp(metadata.st_dev, metadata.st_ino)


@dataclass(slots=True)
class VerifiedDirChain:
    _fds: list[int]
    stamps: tuple[DirStamp, ...]

    @property
    def dir_fd(self) -> int:
        return self._fds[-1]

    def release(self) -> None:
        close_fds(self._fds)

    def __enter__(self) -> VerifiedDirChain:
        return self

    def __exit__(self, *args: object) -> None:
        self.release()


def open_verified_dir(path: Path) -> VerifiedDirChain:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Directory path must be absolute without '..'")
    fds: list[int] = []
    stamps: list[DirStamp] = []
    current_path = Path("/")
    try:
        fds.append(os.open("/", DIRECTORY_FLAGS))
        stamps.append(verify_directory(fds[-1], current_path))
        for part in path.parts[1:]:
            fd = os.open(part, DIRECTORY_FLAGS, dir_fd=fds[-1])
            fds.append(fd)
            current_path /= part
            stamps.append(verify_directory(fd, current_path))
        return VerifiedDirChain(fds, tuple(stamps))
    except BaseException:
        close_fds(fds)
        raise
