"""Файловая проверка cwd; открытым дескриптором владеет вызывающий код."""

from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from core.exec_profile_types import (
    ERR_CWD_OUTSIDE_ROOTS,
    ERR_EXEC_CWD_REQUIRED,
    ERR_INVALID_EXEC_CWD,
    ERR_SENSITIVE_CWD,
    CwdFacts,
    CwdReasonDetail,
)


class _CwdError(ValueError):
    """Отказ cwd_outside_roots с закрытой причиной; текст равен коду."""

    def __init__(self, detail: CwdReasonDetail) -> None:
        super().__init__(ERR_CWD_OUTSIDE_ROOTS)
        self.detail: CwdReasonDetail = detail


@dataclass(frozen=True, slots=True)
class CwdCheckInput:
    profile: str
    requested_cwd: str | None
    allowed_cwd_roots: tuple[str, ...] = ()
    sensitive_roots: tuple[str, ...] = ()
    default_cwd: str | None = None


def close_fd_safely(fd: int | None) -> None:
    """Освобождает дескриптор при завершении проверки или запуска."""
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _valid_path(path: str) -> bool:
    return bool(path) and os.path.isabs(path) and "\x00" not in path and ".." not in path.split("/")


def _system_path(path: str) -> str:
    """Разрешает только системный префикс, сохраняя пользовательские симлинки."""
    for prefix in ("/tmp", "/var", "/etc"):
        if path == prefix or path.startswith(prefix + "/"):
            return os.path.normpath(os.path.realpath(prefix) + path[len(prefix) :])
    return os.path.normpath(path)


def _within(path: str, root: str) -> bool:
    return os.path.commonpath((path, root)) == root


def verify_ancestor_chain_safe(path: str) -> bool:
    """Проверяет тип, владельца и права всей цепочки, включая корень ФС."""
    if not _valid_path(path):
        return False
    current = os.path.normpath(path)
    try:
        while True:
            info = os.stat(current, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid()):
                return False
            if info.st_mode & 0o022:
                return False
            parent = os.path.dirname(current)
            if parent == current:
                return True
            current = parent
    except OSError:
        return False


def open_dir_nofollow(base_root: str, relative_parts: Sequence[str]) -> tuple[int, tuple[int, int]]:
    """Спускается без симлинков; при успехе передаёт владение конечным fd."""
    fd: int | None = os.open(base_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative_parts:
            if not part or part in (".", "..") or "/" in part or "\x00" in part:
                raise ValueError(ERR_INVALID_EXEC_CWD)
            child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        info = os.fstat(fd)
        result = fd, (info.st_dev, info.st_ino)
        fd = None
        return result
    finally:
        close_fd_safely(fd)


def _ancestor_ids(fd: int) -> frozenset[tuple[int, int]]:
    identities: set[tuple[int, int]] = set()
    current = os.dup(fd)
    try:
        while True:
            info = os.fstat(current)
            identity = (info.st_dev, info.st_ino)
            if identity in identities:
                return frozenset(identities)
            identities.add(identity)
            parent = os.open("..", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = parent
    finally:
        close_fd_safely(current)


def _sensitive(path: str, roots: tuple[str, ...], fd: int) -> bool:
    ancestors = _ancestor_ids(fd)
    cwd_info = os.fstat(fd)
    cwd_id = (cwd_info.st_dev, cwd_info.st_ino)
    for root in roots:
        if not _valid_path(root):
            raise ValueError(ERR_INVALID_EXEC_CWD)
        canonical = os.path.realpath(root)
        candidate = path
        if sys.platform == "darwin":
            candidate, canonical = candidate.casefold(), canonical.casefold()
        if _within(candidate, canonical) or _within(canonical, candidate):
            return True
        try:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            continue
        try:
            info = os.fstat(root_fd)
            if (info.st_dev, info.st_ino) in ancestors or cwd_id in _ancestor_ids(root_fd):
                return True
        finally:
            close_fd_safely(root_fd)
    return False


def _create_neutral(path: str) -> None:
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.strip("/").split("/"):
            info = os.fstat(fd)
            if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
                raise _CwdError("neutral_chain_unsafe")
            try:
                os.mkdir(part, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
    finally:
        close_fd_safely(fd)


def _rooted_path(path: str, roots: tuple[str, ...]) -> tuple[str, str]:
    for root in roots:
        if not _valid_path(root):
            raise ValueError(ERR_INVALID_EXEC_CWD)
        canonical = os.path.realpath(root)
        for candidate in (canonical, _system_path(root)):
            if _within(path, candidate):
                relative = os.path.relpath(path, candidate)
                return canonical, os.path.normpath(os.path.join(canonical, relative))
    raise _CwdError("not_in_granted_roots")


def _resolve_path(check: CwdCheckInput) -> tuple[str, str]:
    path = check.requested_cwd
    if path is None:
        if check.profile == "coder":
            raise ValueError(ERR_EXEC_CWD_REQUIRED)
        path = check.default_cwd
        if path is None and check.profile == "ro":
            path = os.path.expanduser("~/.cache/cli-agent-bridge/neutral")
    if path is None or not _valid_path(path):
        raise ValueError(ERR_INVALID_EXEC_CWD)
    path = _system_path(path)
    if check.profile == "ro" and check.requested_cwd is None and check.default_cwd is None:
        _create_neutral(path)
    if (check.profile in ("coder", "ro") and check.requested_cwd is not None) or (
        check.profile == "direct-full" and check.allowed_cwd_roots
    ):
        return _rooted_path(path, check.allowed_cwd_roots)
    if check.profile not in ("ro", "direct-full"):
        raise ValueError(ERR_INVALID_EXEC_CWD)
    return "/", path


def _inspect_open(check: CwdCheckInput) -> tuple[str, int, tuple[int, int]]:
    root, path = _resolve_path(check)
    if not verify_ancestor_chain_safe(root):
        raise _CwdError("root_chain_unsafe")
    relative = os.path.relpath(path, root)
    parts = () if relative == "." else tuple(relative.split("/"))
    fd, identity = open_dir_nofollow(root, parts)
    try:
        if _sensitive(path, check.sensitive_roots, fd):
            raise ValueError(ERR_SENSITIVE_CWD)
        if not verify_ancestor_chain_safe(path) or os.path.realpath(path) != path:
            raise _CwdError("cwd_chain_unsafe")
        current = os.stat(path, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != identity:
            raise _CwdError("identity_changed")
        return path, fd, identity
    except BaseException:
        close_fd_safely(fd)
        raise


def _os_error_detail(exc: OSError) -> CwdReasonDetail:
    """Сводит ошибку ФС к закрытой причине без пути и текста исключения."""
    if isinstance(exc, FileNotFoundError):
        return "cwd_missing"
    if isinstance(exc, NotADirectoryError) or exc.errno in (errno.ENOTDIR, errno.ELOOP):
        return "not_a_directory_or_symlink"
    return "io_denied"


def inspect_exec_cwd(check: CwdCheckInput, *, keep_dir_fd: bool = False) -> CwdFacts:
    """Возвращает fail-closed факты; fd сохраняется только по явному запросу."""
    provided = check.requested_cwd is not None
    try:
        path, fd, identity = _inspect_open(check)
    except ValueError as exc:
        code = str(exc)
        if code not in (
            ERR_INVALID_EXEC_CWD,
            ERR_EXEC_CWD_REQUIRED,
            ERR_CWD_OUTSIDE_ROOTS,
            ERR_SENSITIVE_CWD,
        ):
            code = ERR_INVALID_EXEC_CWD
        return CwdFacts(
            provided,
            False,
            error_code=code,
            is_sensitive=code == ERR_SENSITIVE_CWD,
            reason_detail=exc.detail if isinstance(exc, _CwdError) else None,
        )
    except OSError as exc:
        return CwdFacts(
            provided,
            False,
            error_code=ERR_CWD_OUTSIDE_ROOTS,
            reason_detail=_os_error_detail(exc),
        )
    if not keep_dir_fd:
        close_fd_safely(fd)
    return CwdFacts(
        provided,
        True,
        path,
        True,
        False,
        dev_ino=identity,
        dir_fd=fd if keep_dir_fd else None,
    )


def open_verified_cwd_fd(
    expected_canonical_cwd: str,
    expected_dev_ino: tuple[int, int],
    check: CwdCheckInput,
) -> int:
    """Повторяет проверки перед spawn; вызывающий делает fchdir и закрывает fd."""
    facts = inspect_exec_cwd(check, keep_dir_fd=True)
    if (
        not facts.valid
        or facts.canonical_cwd != expected_canonical_cwd
        or facts.dev_ino != expected_dev_ino
        or facts.dir_fd is None
    ):
        close_fd_safely(facts.dir_fd)
        raise ValueError(facts.error_code or ERR_CWD_OUTSIDE_ROOTS)
    return facts.dir_fd
