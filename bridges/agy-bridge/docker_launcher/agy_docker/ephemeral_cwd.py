"""Эфемерные read-only cwd (cel-runs, zc-agy-*/clean-cwd, light-loop-*/cwd) для agy docker bridge."""

from __future__ import annotations

import os
import re
import stat
import tempfile
from collections.abc import Sequence
from pathlib import Path

from .contracts import DockerConfig

_SLUG = re.compile(r"[A-Za-z0-9._-]+")
_FORMS: dict[str, re.Pattern[str]] = {
    "clean-cwd": re.compile(r"zc-agy-[A-Za-z0-9._-]+"),
    "cwd": re.compile(r"light-loop-[A-Za-z0-9._-]+"),
}


def _abs(path: Path) -> Path:
    """Нормализованный абсолютный путь без resolve() (symlink не раскрываются)."""
    return Path(os.path.abspath(str(path.expanduser())))


def _real(path: Path) -> Path:
    """Resolve с безопасным fallback на abspath."""
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError):
        return _abs(path)


def _contained(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _overlaps(left: Path, right: Path) -> bool:
    return _contained(left, right) or _contained(right, left)


def _temp_roots(cfg: DockerConfig) -> list[str]:
    """Кандидаты системного temp root; первый элемент всегда /tmp."""
    names = ["/tmp", tempfile.gettempdir()]
    if cfg.tmpdir is not None:
        names.append(str(cfg.tmpdir))
    else:
        env = os.environ.get("TMPDIR")
        if env:
            names.append(env)
    return names


def _match(path: Path, roots: Sequence[Path], tmp: Path) -> Path | None:
    """Структурная проверка трёх узких форм; возвращает temp root или None.

    Для cel-runs возвращается сам temp root, чтобы цепочка включала cel-runs.
    """
    cel = tmp / "cel-runs"
    parts = path.relative_to(cel).parts if cel in path.parents else ()
    if parts and _SLUG.fullmatch(parts[0]) is not None:
        return tmp
    pattern = _FORMS.get(path.name)
    if pattern is None or pattern.fullmatch(path.parent.name) is None:
        return None
    holder = path.parent.parent
    return next((root for root in roots if root in (holder, holder.parent)), None)


def _dir_ok(path: Path) -> bool:
    """Реальный каталог (не symlink) владельца uid без g/o write."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return False
    return (info.st_mode & 0o022) == 0


def _root_ok(path: Path) -> bool:
    """Системный temp root: root-owned sticky ИЛИ собственный без g/o write."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if info.st_uid == 0 and (info.st_mode & stat.S_ISVTX) != 0:
        return True
    return info.st_uid == os.getuid() and (info.st_mode & 0o022) == 0


def _chain_ok(path: Path, base: Path) -> bool:
    """Каждый каталог от path вверх до base (base исключён) безопасен."""
    if base not in path.parents:
        return False
    current = path
    while current != base:
        if not _dir_ok(current):
            return False
        current = current.parent
    return True


def classify_ephemeral_cwd(
    cfg: DockerConfig,
    cwd: Path,
    resolved: Path,
    workspace: Path,
    deny_roots: Sequence[Path],
) -> tuple[str, Path, Path, bool, str] | None:
    """Классифицировать эфемерный read-only cwd; None, если форма не совпала.

    Fail-closed: при структурном совпадении любая неудачная проверка даёт deny.
    """
    names = _temp_roots(cfg)
    raw_roots = [_abs(Path(name)) for name in names]
    res_roots = [_real(Path(name)) for name in names]
    raw = _abs(cwd)
    res_base = _match(resolved, res_roots, res_roots[0])
    raw_base = _match(raw, raw_roots, raw_roots[0])
    if res_base is None and raw_base is None:
        return None
    unsafe = ("deny", resolved, resolved, False, "ephemeral_cwd_unsafe")
    if res_base is None or (raw != resolved and raw_base is None):
        return unsafe
    guards = (
        *deny_roots,
        workspace,
        _real(cfg.slots_root),
        _real(cfg.launch_root),
        _real(cfg.real_home),
    )
    ok = (
        not cwd.is_symlink()
        and _root_ok(res_base)
        and _chain_ok(resolved, res_base)
        and (raw_base is None or _chain_ok(raw, raw_base))
        and not any(_overlaps(resolved, guard) for guard in guards)
    )
    if not ok:
        return unsafe
    return "ephemeral_ro", resolved, resolved, False, "ephemeral_ro_cwd"
