"""Разрешение путей и безопасные файловые операции инструментов exec-loop."""

# pyright: strict

from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import stat
import tempfile
from typing import Final

from core.exec_loop_policy import (
    PathAccessMode, allow_read_outside_cwd, validate_path_text,
)
from core.exec_loop_types import ExecLoopContext

MAX_READ_FILE_BYTES: Final[int] = 16 * 1024 * 1024


def read_regular_file(path: Path) -> bytes:
    """Открыть обычный файл без следования ссылкам и блокировки на FIFO."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not_regular_file")
        if info.st_size > MAX_READ_FILE_BYTES:
            raise ValueError("file_too_large")
        raw = stream.read(MAX_READ_FILE_BYTES + 1)
        if len(raw) > MAX_READ_FILE_BYTES:
            raise ValueError("file_too_large")
        return raw


def atomic_write_text(target: Path, content: str) -> None:
    """Заменить файл атомарно с сохранением прав, без перезаписи симлинков и hardlink-инодов."""
    try:
        info = os.lstat(target)
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("path_outside_cwd")
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise ValueError("hardlink_target_forbidden")
        mode = stat.S_IMODE(info.st_mode)
    except FileNotFoundError:
        mode = 0o644
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            _ = stream.write(content.encode("utf-8"))
            stream.close()
            os.chmod(temporary, mode)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def _check_sensitive_roots(target: str, sensitive_roots: tuple[str, ...]) -> None:
    """Отклонить пути внутри чувствительных корней и их родительских каталогов."""
    if not sensitive_roots:
        return
    is_darwin = os.uname().sysname == "Darwin"
    for root in sensitive_roots:
        sensitive = os.path.realpath(os.path.expanduser(root))
        checked = target
        if is_darwin:
            checked, sensitive = checked.casefold(), sensitive.casefold()
        try:
            common = os.path.commonpath((checked, sensitive))
        except ValueError:
            continue
        if common in (checked, sensitive):
            raise ValueError("sensitive_path")


def _is_within_cwd(target: str, cwd: str) -> bool:
    """Проверить нахождение реального пути внутри канонического рабочего каталога."""
    try:
        return os.path.commonpath((target, cwd)) == cwd
    except ValueError:
        return False


def resolve_tool_path(raw_path: str, ctx: ExecLoopContext, mode: PathAccessMode) -> Path:
    """Проверить и разрешить путь инструмента согласно режиму доступа и политике."""
    if not ctx.canonical_cwd or not os.path.isabs(ctx.canonical_cwd):
        raise ValueError("invalid_cwd")
    outside_allowed = (mode is PathAccessMode.READ) and allow_read_outside_cwd(ctx)
    if error := validate_path_text(raw_path, allow_parent_traversal=outside_allowed):
        raise ValueError(error)
    cwd = os.path.realpath(ctx.canonical_cwd)
    expanded = os.path.expanduser(raw_path) if outside_allowed and raw_path.startswith("~") else raw_path
    candidate = Path(cwd) / expanded
    if mode is PathAccessMode.WRITE and os.path.islink(candidate):
        raise ValueError("path_outside_cwd")
    target = os.path.realpath(candidate)
    if not outside_allowed and not _is_within_cwd(target, cwd):
        raise ValueError("path_outside_cwd")
    _check_sensitive_roots(target, ctx.sensitive_roots)
    return Path(target)


def resolve_confined_path(
    raw_path: str, ctx: ExecLoopContext, *, allow_missing_leaf: bool = False,
) -> Path:
    """Проверить путь с обязательной привязкой к рабочему каталогу запроса."""
    if allow_missing_leaf:
        return resolve_tool_path(raw_path, ctx, PathAccessMode.WRITE)
    confined_ctx = replace(ctx, unrestricted_coder=False)
    return resolve_tool_path(raw_path, confined_ctx, PathAccessMode.READ)
