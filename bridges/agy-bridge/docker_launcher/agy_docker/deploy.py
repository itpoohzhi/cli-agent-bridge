"""Atomic source-only launcher deployment with SHA-256 and mode verification."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from pathlib import Path

from .bundle_sources import (
    DeployParityError,
    _file_mode,
    _regular_file,
    collect_source_files,
    default_launcher_source_dir,
    default_repo_root,
    deploy_runtime_state_files,
    verify_runtime_state_parity,
)

__all__ = [
    "EXEC_FILES",
    "DeployParityError",
    "collect_source_files",
    "deploy_launcher",
    "verify_deploy_parity",
]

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


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _check_dir(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise DeployParityError(f"unsafe target dir: {path}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise DeployParityError(f"unsafe target dir (not a real dir): {path}")
    if info.st_uid != os.getuid() or (info.st_mode & 0o022) != 0:
        raise DeployParityError(f"unsafe target dir (owner/mode): {path}")


def _ensure_dir(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        _ensure_dir(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
    _check_dir(path)


def _atomic_write(dst: Path, data: bytes, mode: int) -> None:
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


def _locations(source_or_target: Path, target_dir: Path | None) -> tuple[Path, Path, Path]:
    if target_dir is None:
        return default_launcher_source_dir(), source_or_target, default_repo_root()
    source = source_or_target.resolve()
    return source, target_dir, source.parents[2]


def deploy_launcher(
    source_or_target: Path, target_dir: Path | None = None, backup_dir: Path | None = None
) -> dict[str, str]:
    """Deploy launcher and runtime_state sources; never back up runtime state."""
    source, target, root = _locations(source_or_target, target_dir)
    files = collect_source_files(source)
    # Validate runtime sources before making any destination changes.
    _ = verify_runtime_state_parity(root, target)
    digests: dict[str, str] = {}
    _ensure_dir(target)
    for rel in files:
        if Path(rel).parts[0] in _PRESERVED:
            raise DeployParityError(f"refusing to overwrite preserved artifact: {rel}")
        dst = target / rel
        data = (source / rel).read_bytes()
        mode = _file_mode(rel)
        if backup_dir is not None and _regular_file(dst):
            _atomic_write(backup_dir / rel, dst.read_bytes(), mode)
        _atomic_write(dst, data, mode)
        digest = hashlib.sha256(data).hexdigest()
        if _sha256(dst) != digest:
            raise DeployParityError(f"deploy parity mismatch: {rel}")
        digests[rel] = digest
    digests.update(deploy_runtime_state_files(root, target, _atomic_write))
    return digests


def verify_deploy_parity(
    source_or_target: Path, target_dir: Path | None = None
) -> list[str]:
    """Return missing or differing paths; an empty list means full parity."""
    source, target, root = _locations(source_or_target, target_dir)
    problems: list[str] = []
    for rel in collect_source_files(source):
        src, dst = source / rel, target / rel
        try:
            ok = (
                _regular_file(src)
                and _regular_file(dst)
                and _sha256(src) == _sha256(dst)
                and (dst.lstat().st_mode & 0o7777) == _file_mode(rel)
            )
        except OSError:
            ok = False
        if not ok:
            problems.append(rel)
    problems.extend(verify_runtime_state_parity(root, target))
    return problems
