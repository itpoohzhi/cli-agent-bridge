"""Атомарный deploy docker-launcher agy с SHA-256 parity-проверкой (AD-002).

Копируются только исходники launcher; runtime-артефакты (cli-slot, image-id,
docker-slots/, agy-cli.sh, sync-slots.sh, docker-dispatch.log) не затрагиваются.
"""

from __future__ import annotations

import hashlib
import os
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
_PRESERVED: frozenset[str] = frozenset(
    {"cli-slot", "image-id", "docker-slots", "agy-cli.sh", "sync-slots.sh", "docker-dispatch.log"}
)
_EXEC_MODE = 0o700
_DATA_MODE = 0o600


class DeployParityError(RuntimeError):
    """Развёрнутый файл не совпал по SHA-256 с исходником."""


def _sha256(path: Path) -> str:
    """SHA-256 содержимого файла в виде hex-строки."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_mode(rel: str) -> int:
    """0o700 для исполняемых файлов launcher, 0o600 для прочих модулей."""
    return _EXEC_MODE if Path(rel).name in EXEC_FILES else _DATA_MODE


def _atomic_write(dst: Path, data: bytes, mode: int) -> None:
    """Запись во временный файл рядом + атомарная замена (os.replace семантика)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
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
    """Launcher-файлы верхнего уровня + отсортированные agy_docker/*.py."""
    top = [name for name in _TOP_LEVEL if (source_dir / name).is_file()]
    package = source_dir / _PACKAGE_DIR
    modules = sorted(
        f"{_PACKAGE_DIR}/{path.name}" for path in package.glob("*.py") if path.is_file()
    )
    return [*top, *modules]


def deploy_launcher(
    source_dir: Path, target_dir: Path, backup_dir: Path | None = None
) -> dict[str, str]:
    """Атомарно разворачивает launcher и возвращает {rel_path: sha256}."""
    digests: dict[str, str] = {}
    target_dir.mkdir(parents=True, exist_ok=True)
    for rel in collect_source_files(source_dir):
        if rel in _PRESERVED:
            continue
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
    """Список отсутствующих/несовпадающих путей ([] = полный parity)."""
    problems: list[str] = []
    for rel in collect_source_files(source_dir):
        src = source_dir / rel
        dst = target_dir / rel
        if not src.is_file() or not dst.is_file() or _sha256(src) != _sha256(dst):
            problems.append(rel)
    return problems
