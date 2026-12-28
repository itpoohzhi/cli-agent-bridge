"""Чтение обычных файлов и открытие каталогов без переходов по ссылкам."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TypedDict, cast

from .models import ScanFailure


class _NotRegularFile(OSError):
    pass


_MISSING_SOURCE_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


@dataclass(frozen=True)
class SourceSnapshot:
    sources: dict[str, bytes]
    failures: tuple[ScanFailure, ...]


class SourceSnapshotOptions(TypedDict, total=False):
    snapshot: SourceSnapshot | None
    sources: Mapping[str, bytes] | None


def resolve_source_snapshot(
    repo: Path, tracked: Sequence[str], *,
    snapshot: SourceSnapshot | None = None, sources: Mapping[str, bytes] | None = None,
) -> SourceSnapshot:
    if sources is not None:
        if snapshot is not None:
            raise ValueError("snapshot and sources are mutually exclusive")
        return SourceSnapshot(dict(sources), ())
    return snapshot if snapshot is not None else capture_sources(repo, tracked)


def git_output(repo: Path, args: Sequence[str]) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=False,
    )
    if result.returncode:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise ValueError(message or f"git exited with status {result.returncode}")
    return result.stdout.decode("utf-8", "surrogateescape")


def list_tracked_files(repo: Path) -> list[str]:
    return [path for path in git_output(repo, ("ls-files", "-z")).split("\0") if path]


def posix_open_flags(*names: str) -> int:
    flags = 0
    for name in names:
        flag = getattr(os, name, None)
        if not isinstance(flag, int):
            raise OSError(errno.ENOTSUP, f"missing open flag {name}")
        flags |= flag
    return flags


def is_private(info: os.stat_result) -> bool:
    get_uid = cast("Callable[[], int] | None", getattr(os, "getuid", None))
    return get_uid is not None and info.st_uid == get_uid() and not info.st_mode & 0o077


def _directory_child(directory: int, name: str, *, create: bool) -> int:
    flags = os.O_RDONLY | posix_open_flags("O_DIRECTORY", "O_NOFOLLOW")
    try:
        return os.open(name, flags, dir_fd=directory)
    except FileNotFoundError:
        if not create:
            raise
        with suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=directory)
        return os.open(name, flags, dir_fd=directory)


def _open_directory(path: Path) -> int:
    return os.open(path, os.O_RDONLY | posix_open_flags("O_DIRECTORY", "O_NOFOLLOW"))


@contextmanager
def _directory_chain(anchor: Path | int, parts: Sequence[str], *, create: bool = False) -> Generator[int]:
    root_fd = anchor if isinstance(anchor, int) else _open_directory(anchor)
    directory = root_fd
    try:
        for part in parts:
            child = _directory_child(directory, part, create=create)
            if directory != root_fd:
                os.close(directory)
            directory = child
        yield directory
    finally:
        if directory != root_fd:
            os.close(directory)
        if not isinstance(anchor, int):
            os.close(root_fd)


def _cache_anchor_and_parts(path: Path) -> tuple[Path, tuple[str, ...]]:
    anchor = Path(path.anchor or ".")
    parts = path.parts[1:] if path.anchor else path.parts
    if sys.platform != "darwin" or not path.is_absolute() or len(path.parts) < 2:
        return anchor, parts
    name = path.parts[1]
    if name not in ("tmp", "var", "etc"):
        return anchor, parts
    alias = f"/{name}"
    target = f"/private/{name}"
    with suppress(OSError):
        info = os.lstat(alias)
        if (
            stat.S_ISLNK(info.st_mode)
            and info.st_uid == 0
            and os.readlink(alias) in (target[1:], target)
        ):
            return Path(target), path.parts[2:]
    return anchor, parts


@contextmanager
def open_cache_directory(path: Path) -> Generator[int]:
    """Создать недостающие каталоги и вернуть дескриптор конечного каталога."""
    anchor, parts = _cache_anchor_and_parts(path)
    with _directory_chain(anchor, parts, create=True) as directory:
        yield directory


def _relative_parts(rel: str) -> tuple[str, ...]:
    path = PurePosixPath(rel)
    if not path.parts or path.is_absolute() or ".." in path.parts or "\0" in rel:
        raise _NotRegularFile(rel)
    if sys.platform == "win32" and (":" in rel or "\\" in rel):
        raise _NotRegularFile(rel)
    return path.parts


@contextmanager
def _posix_source_descriptor(anchor: Path | int, parts: tuple[str, ...]) -> Generator[int]:
    with _directory_chain(anchor, parts[:-1]) as directory:
        filename = parts[-1]
        info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise _NotRegularFile(filename)
        flags = os.O_RDONLY | posix_open_flags("O_NOFOLLOW", "O_NONBLOCK")
        descriptor = os.open(filename, flags, dir_fd=directory)
        try:
            yield descriptor
        finally:
            os.close(descriptor)


_source_descriptor: Callable[[Path, tuple[str, ...]], AbstractContextManager[int]] = _posix_source_descriptor
if sys.platform == "win32":
    from ctypes import WinDLL, WinError, create_unicode_buffer
    from ctypes.wintypes import DWORD, HANDLE, LPWSTR
    from msvcrt import get_osfhandle

    def _windows_handle_path(descriptor: int) -> Path:
        query = WinDLL("kernel32", use_last_error=True)["GetFinalPathNameByHandleW"]
        query.argtypes = [HANDLE, LPWSTR, DWORD, DWORD]
        query.restype = DWORD
        get_path = cast("Callable[[int, object, int, int], int]", query)
        handle = get_osfhandle(descriptor)
        size = get_path(handle, None, 0, 0)
        if not size:
            raise WinError()
        buffer = create_unicode_buffer(size)
        length = get_path(handle, buffer, size, 0)
        if not 0 < length < size:
            raise WinError()
        name = cast("str", buffer.value)
        if name.startswith("\\\\?\\UNC\\"):
            return Path("\\\\" + name.removeprefix("\\\\?\\UNC\\"))
        return Path(name.removeprefix("\\\\?\\"))

    @contextmanager
    def _windows_source_descriptor(repo: Path, parts: tuple[str, ...]) -> Generator[int]:
        path = repo
        # Windows не предоставляет openat через os.open. До чтения сверяем путь открытого файла.
        for index, part in enumerate(parts):
            path = path / part
            info = path.lstat()
            check_type = stat.S_ISREG if index == len(parts) - 1 else stat.S_ISDIR
            if not check_type(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise _NotRegularFile(path)
        descriptor = os.open(path, os.O_RDONLY | os.O_BINARY)
        try:
            if os.fspath(_windows_handle_path(descriptor)) != os.fspath(path):
                raise _NotRegularFile(path)
            yield descriptor
        finally:
            os.close(descriptor)
    _source_descriptor = _windows_source_descriptor


@contextmanager
def _open_regular(anchor: Path | int, rel: str) -> Generator[int]:
    try:
        parts = _relative_parts(rel)
        source = _posix_source_descriptor(anchor, parts) if isinstance(anchor, int) else _source_descriptor(anchor, parts)
        with source as descriptor:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise _NotRegularFile(rel)
            yield descriptor
    except OSError as exc:
        if exc.errno in _MISSING_SOURCE_ERRNOS:
            raise _NotRegularFile(rel) from exc
        raise


def regular_repo_file(repo: Path, rel: str) -> bool:
    """Проверить, что путь открывается как обычный файл в репозитории."""
    try:
        with _open_regular(repo, rel):
            return True
    except OSError:
        return False


def read_repo_file(repo: Path, rel: str) -> bytes:
    """Читать только из дескриптора, прошедшего проверку типа."""
    return _read_source(repo, rel)


def _read_source(anchor: Path | int, rel: str) -> bytes:
    with _open_regular(anchor, rel) as descriptor, os.fdopen(descriptor, "rb", closefd=False) as stream:
        return stream.read()


def capture_sources(repo: Path, tracked: Sequence[str]) -> SourceSnapshot:
    """Сохранить содержимое и ошибки чтения Python-файлов."""
    files = [rel for rel in tracked if rel.endswith(".py")]
    if files and os.name == "posix":
        return _capture_posix(repo, files)
    return _capture_files(repo, files)


def _capture_posix(repo: Path, files: Sequence[str]) -> SourceSnapshot:
    try:
        root_fd = _open_directory(repo)
    except OSError as exc:
        return SourceSnapshot({}, tuple(_root_failure(rel, exc) for rel in files))
    try:
        return _capture_files(root_fd, files)
    finally:
        os.close(root_fd)


def _root_failure(rel: str, error: OSError) -> ScanFailure:
    try:
        _ = _relative_parts(rel)
    except _NotRegularFile as exc:
        error = exc
    return _source_failure(rel, error)


def _source_failure(rel: str, error: OSError) -> ScanFailure:
    if isinstance(error, _NotRegularFile) or error.errno in _MISSING_SOURCE_ERRNOS:
        return ScanFailure(rel, "not_regular_file", "", "not a regular file")
    return ScanFailure(rel, "read_error", "", type(error).__name__)


def _capture_files(anchor: Path | int, files: Sequence[str]) -> SourceSnapshot:
    sources: dict[str, bytes] = {}
    failures: list[ScanFailure] = []
    for rel in files:
        try:
            sources[rel] = _read_source(anchor, rel)
        except OSError as exc:
            failures.append(_source_failure(rel, exc))
    return SourceSnapshot(sources, tuple(failures))
