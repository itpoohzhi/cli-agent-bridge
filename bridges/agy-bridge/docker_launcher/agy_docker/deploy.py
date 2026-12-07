"""Атомарный deploy docker-launcher agy с SHA-256 parity-проверкой (AD-002).

Копируются только исходники launcher; runtime-артефакты (cli-slot, image-id,
docker-slots/, agy-cli.sh, sync-slots.sh, docker-dispatch.log) не затрагиваются.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from pathlib import Path

__all__ = ["EXEC_FILES", "collect_source_files", "deploy_launcher", "verify_deploy_parity"]

_TOP_LEVEL: tuple[str, ...] = (
    "agy-docker-dispatch.sh",
    "agy-docker-launcher",
    "dispatch_main.py",
    "launch_main.py",
)
EXEC_FILES: frozenset[str] = frozenset(_TOP_LEVEL)
_PACKAGE_DIR = "agy_docker"
_REQUIRED_PACKAGE_MODULES: tuple[str, ...] = (
    "agy_docker/__init__.py",
    "agy_docker/audit.py",
    "agy_docker/cleanup.py",
    "agy_docker/contracts.py",
    "agy_docker/deploy.py",
    "agy_docker/dispatch.py",
    "agy_docker/ephemeral_cwd.py",
    "agy_docker/launch.py",
    "agy_docker/oauth_client.py",
    "agy_docker/paths.py",
    "agy_docker/policy.py",
    "agy_docker/selection.py",
    "agy_docker/slot_keepalive.py",
    "agy_docker/slot_publish.py",
    "agy_docker/token_guard.py",
    "agy_docker/token_guard_runtime.py",
)
_EMPTY_ALLOWED: frozenset[str] = frozenset({"agy_docker/__init__.py"})
_PRESERVED: frozenset[str] = frozenset(
    {"cli-slot", "image-id", "docker-slots", "agy-cli.sh", "sync-slots.sh", "docker-dispatch.log"}
)
_EXEC_MODE = 0o700
_DATA_MODE = 0o600
_DIR_MODE = 0o700


class DeployParityError(RuntimeError):
    """Неполный источник, небезопасный target или несовпадение SHA-256/mode."""


def _sha256(path: Path) -> str:
    """SHA-256 содержимого файла в виде hex-строки."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_mode(rel: str) -> int:
    """0o700 для исполняемых файлов launcher, 0o600 для прочих модулей."""
    return _EXEC_MODE if Path(rel).name in EXEC_FILES else _DATA_MODE


def _regular_file(path: Path) -> bool:
    """Только настоящий regular file (symlink/каталог/спецфайл отвергаются)."""
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode)


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _check_dir(path: Path) -> None:
    """Каталог назначения: не symlink, владелец = текущий uid, без g/o-write."""
    try:
        info = path.lstat()
    except OSError as exc:
        msg = f"unsafe target dir: {path}"
        raise DeployParityError(msg) from exc
    if not stat.S_ISDIR(info.st_mode):
        msg = f"unsafe target dir (not a real dir): {path}"
        raise DeployParityError(msg)
    if info.st_uid != os.getuid() or (info.st_mode & 0o022) != 0:
        msg = f"unsafe target dir (owner/mode): {path}"
        raise DeployParityError(msg)


def _ensure_dir(path: Path) -> None:
    """Создаёт отсутствующие каталоги с mode=0o700, существующие проверяет."""
    if not path.exists() and not path.is_symlink():
        _ensure_dir(path.parent)
        path.mkdir(mode=_DIR_MODE, exist_ok=True)
        return
    _check_dir(path)


def _atomic_write(dst: Path, data: bytes, mode: int) -> None:
    """Запись во временный файл рядом + атомарная замена (os.replace семантика)."""
    _ensure_dir(dst.parent)
    fd, tmp_name = tempfile.mkstemp(dir=str(dst.parent), prefix=f".{dst.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            _ = handle.write(data)
        tmp.chmod(mode)
        _ = tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def collect_source_files(source_dir: Path) -> list[str]:
    """Полный список исходников; неполный/пустой источник -> DeployParityError."""
    package = source_dir / _PACKAGE_DIR
    required = (*_TOP_LEVEL, *_REQUIRED_PACKAGE_MODULES)
    present = {
        f"{_PACKAGE_DIR}/{path.name}" for path in package.glob("*.py") if _regular_file(path)
    }
    extras = sorted(present - set(_REQUIRED_PACKAGE_MODULES))
    files = [*required, *extras]
    absent = [rel for rel in required if not _regular_file(source_dir / rel)]
    empty = [
        rel
        for rel in files
        if rel not in absent and rel not in _EMPTY_ALLOWED and _file_size(source_dir / rel) == 0
    ]
    problems = [*absent, *empty]
    if problems:
        msg = f"incomplete source_dir: missing={problems}"
        raise DeployParityError(msg)
    return files


def deploy_launcher(
    source_dir: Path, target_dir: Path, backup_dir: Path | None = None
) -> dict[str, str]:
    """Атомарно разворачивает launcher и возвращает {rel_path: sha256}."""
    files = collect_source_files(source_dir)
    digests: dict[str, str] = {}
    _ensure_dir(target_dir)
    for rel in files:
        if rel in _PRESERVED or Path(rel).parts[0] in _PRESERVED:
            msg = f"refusing to overwrite preserved artifact: {rel}"
            raise DeployParityError(msg)
        dst = target_dir / rel
        data = (source_dir / rel).read_bytes()
        mode = _file_mode(rel)
        if backup_dir is not None and dst.is_file():
            _atomic_write(backup_dir / rel, dst.read_bytes(), mode)
        _atomic_write(dst, data, mode)
        digest = hashlib.sha256(data).hexdigest()
        if _sha256(dst) != digest:
            msg = f"deploy parity mismatch: {rel}"
            raise DeployParityError(msg)
        digests[rel] = digest
    return digests


def verify_deploy_parity(source_dir: Path, target_dir: Path) -> list[str]:
    """Список отсутствующих/несовпадающих путей ([] = полный parity по hash+mode)."""
    problems: list[str] = []
    for rel in collect_source_files(source_dir):
        src = source_dir / rel
        dst = target_dir / rel
        try:
            ok = (
                _regular_file(src)
                and _regular_file(dst)
                and _sha256(src) == _sha256(dst)
                and (dst.lstat().st_mode & 0o777) == _file_mode(rel)
            )
        except OSError:
            ok = False
        if not ok:
            problems.append(rel)
    return problems
