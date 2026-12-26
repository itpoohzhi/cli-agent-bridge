"""Source-only launcher bundles and runtime_state deployment."""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

RUNTIME_STATE_MODULES: tuple[str, ...] = (
    "runtime_state/__init__.py",
    "runtime_state/config.py",
    "runtime_state/contracts.py",
    "runtime_state/fd_walk.py",
    "runtime_state/filesystem.py",
    "runtime_state/layout.py",
)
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
    "agy_docker/egress.py",
    "agy_docker/launch.py",
    "agy_docker/oauth_client.py",
    "agy_docker/paths.py",
    "agy_docker/policy.py",
    "agy_docker/selection.py",
    "agy_docker/slot_keepalive.py",
    "agy_docker/slot_publish.py",
    "agy_docker/token_guard.py",
    "agy_docker/state_profile.py",
    "agy_docker/state_runtime.py",
    "agy_docker/bundle_sources.py",
)
_EMPTY_ALLOWED = frozenset({"agy_docker/__init__.py"})


class DeployParityError(RuntimeError):
    """Incomplete source, unsafe destination, or hash/mode mismatch."""


@dataclass(frozen=True, slots=True)
class BundleEntry:
    path: str
    sha256: str
    mode: int


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def default_launcher_source_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def _file_mode(rel: str) -> int:
    return 0o700 if rel in EXEC_FILES else 0o600


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def collect_source_files(source_dir: Path | None = None) -> list[str]:
    source = default_launcher_source_dir() if source_dir is None else source_dir
    required = (*_TOP_LEVEL, *_REQUIRED_PACKAGE_MODULES)
    present = {
        f"{_PACKAGE_DIR}/{path.name}"
        for path in (source / _PACKAGE_DIR).glob("*.py")
        if _regular_file(path)
    }
    files = [*required, *sorted(present - set(_REQUIRED_PACKAGE_MODULES))]
    absent = [rel for rel in required if not _regular_file(source / rel)]
    empty = [
        rel
        for rel in files
        if rel not in absent and rel not in _EMPTY_ALLOWED and _file_size(source / rel) == 0
    ]
    if absent or empty:
        raise DeployParityError(f"incomplete source_dir: missing={absent + empty}")
    return files


def _runtime_sources(repo_root: Path) -> dict[str, bytes]:
    sources: dict[str, bytes] = {}
    for rel in RUNTIME_STATE_MODULES:
        path = repo_root / rel
        if not _regular_file(path):
            raise DeployParityError(f"incomplete runtime_state source: {rel}")
        data = path.read_bytes()
        if not data and not rel.endswith("/__init__.py"):
            raise DeployParityError(f"empty runtime_state source: {rel}")
        sources[rel] = data
    return sources


def build_bundle_manifest(repo_root: Path | None = None) -> tuple[BundleEntry, ...]:
    root = default_repo_root() if repo_root is None else repo_root
    source = root / "bridges" / "agy-bridge" / "docker_launcher"
    entries = [
        BundleEntry(
            rel,
            hashlib.sha256((source / rel).read_bytes()).hexdigest(),
            _file_mode(rel),
        )
        for rel in collect_source_files(source)
    ]
    entries.extend(
        BundleEntry(rel, hashlib.sha256(data).hexdigest(), 0o600)
        for rel, data in _runtime_sources(root).items()
    )
    return tuple(sorted(entries, key=lambda entry: entry.path))


def deploy_runtime_state_files(
    repo_root: Path,
    target_dir: Path,
    atomic_write: Callable[[Path, bytes, int], None],
) -> dict[str, str]:
    digests: dict[str, str] = {}
    for rel, data in _runtime_sources(repo_root).items():
        atomic_write(target_dir / rel, data, 0o600)
        digests[rel] = hashlib.sha256(data).hexdigest()
    problems = verify_runtime_state_parity(repo_root, target_dir)
    if problems:
        raise DeployParityError(f"runtime_state parity mismatch: {problems}")
    return digests


def verify_runtime_state_parity(repo_root: Path, target_dir: Path) -> list[str]:
    problems: list[str] = []
    for rel, data in _runtime_sources(repo_root).items():
        dst = target_dir / rel
        try:
            ok = (
                _regular_file(dst)
                and hashlib.sha256(dst.read_bytes()).digest()
                == hashlib.sha256(data).digest()
                and (dst.lstat().st_mode & 0o7777) == 0o600
            )
        except OSError:
            ok = False
        if not ok:
            problems.append(rel)
    return problems
