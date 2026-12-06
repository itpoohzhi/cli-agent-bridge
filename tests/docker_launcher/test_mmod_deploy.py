"""Deploy parity and M-MOD line-budget guards for the docker launcher."""

from __future__ import annotations

import contextlib
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


def _find_root() -> Path:
    for cand in Path(__file__).resolve().parents:
        if (cand / "bridges" / "agy-bridge").is_dir():
            return cand
    return Path(__file__).resolve().parents[2]


_ROOT = _find_root()
_BRIDGE = _ROOT / "bridges" / "agy-bridge"
for _p in (_BRIDGE, _BRIDGE / "docker_launcher"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _mod(*names: str) -> Any:
    for name in names:
        with contextlib.suppress(ImportError):
            return importlib.import_module(name)
    msg = f"missing modules: {names}"
    raise ImportError(msg)


deploy = _mod("docker_launcher.agy_docker.deploy", "agy_docker.deploy")

REAL_LAUNCHER_DIR = _BRIDGE / "docker_launcher"
_EXEC = (
    "agy-docker-dispatch.sh",
    "agy-docker-launcher",
    "dispatch_main.py",
    "launch_main.py",
)
_REQUIRED_MODULES = (
    "__init__.py",
    "audit.py",
    "cleanup.py",
    "contracts.py",
    "deploy.py",
    "dispatch.py",
    "launch.py",
    "paths.py",
    "policy.py",
    "selection.py",
    "slot_publish.py",
    "token_guard.py",
)
_LEGACY = (
    "bridges/agy-bridge/server.py",
    "bridges/agy-bridge/agy_runtime/persistent_run_hooks.py",
)
_LIMIT = 300


def _source(root: Path) -> Path:
    src = root / "src"
    pkg = src / "agy_docker"
    pkg.mkdir(parents=True)
    for name in _EXEC:
        (src / name).write_text(f"#!/bin/sh\n# {name}\nexit 0\n", encoding="utf-8")
    for name in _REQUIRED_MODULES:
        body = '"""pkg"""\n' if name == "__init__.py" else "VALUE = 1\n"
        (pkg / name).write_text(body, encoding="utf-8")
    return src


def _target(root: Path) -> Path:
    dst = root / "dst"
    (dst / "docker-slots" / "slotA").mkdir(parents=True)
    (dst / "agy-docker-dispatch.sh").write_text("old dispatch\n", encoding="utf-8")
    (dst / "cli-slot").write_text("slotA\n", encoding="utf-8")
    (dst / "image-id").write_text("test-img:1\n", encoding="utf-8")
    (dst / "agy-cli.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    token = dst / "docker-slots" / "slotA" / "token.json"
    token.write_text("{}\n", encoding="utf-8")
    return dst


def test_deploy_preserves_runtime_state(tmp_path: Path) -> None:
    """Deploy backs up overwritten files, keeps slot state, enforces 0o700."""
    src = _source(tmp_path)
    dst = _target(tmp_path)
    backup = tmp_path / "backup"
    digests = deploy.deploy_launcher(src, dst, backup_dir=backup)
    assert set(digests) == set(deploy.collect_source_files(src))
    assert deploy.verify_deploy_parity(src, dst) == []
    assert (dst / "cli-slot").read_text(encoding="utf-8") == "slotA\n"
    assert (dst / "image-id").read_text(encoding="utf-8") == "test-img:1\n"
    assert (dst / "agy-cli.sh").is_file()
    token = dst / "docker-slots" / "slotA" / "token.json"
    assert token.read_text(encoding="utf-8") == "{}\n"
    assert list(backup.rglob("*"))
    old = backup / "agy-docker-dispatch.sh"
    assert old.read_text(encoding="utf-8") == "old dispatch\n"
    for name in _EXEC:
        assert (dst / name).stat().st_mode & 0o777 == 0o700
    module = dst / "agy_docker" / "contracts.py"
    assert module.stat().st_mode & 0o777 == 0o600
    (dst / "dispatch_main.py").write_text("tampered\n", encoding="utf-8")
    assert deploy.verify_deploy_parity(src, dst) == ["dispatch_main.py"]


def test_deploy_and_parity_fail_on_incomplete_source(tmp_path: Path) -> None:
    """Empty/partial sources raise DeployParityError instead of no-oping."""
    dst = _target(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    partial = _source(tmp_path / "partial")
    (partial / "agy-docker-dispatch.sh").unlink()
    for src in (empty, partial):
        with pytest.raises(deploy.DeployParityError):
            deploy.deploy_launcher(src, dst)
        with pytest.raises(deploy.DeployParityError):
            deploy.verify_deploy_parity(src, dst)
    kept = (dst / "agy-docker-dispatch.sh").read_text(encoding="utf-8")
    assert kept == "old dispatch\n"


def test_deploy_and_parity_real_repo_and_missing_module(tmp_path: Path) -> None:
    """F-012: real launcher tree deploys at parity; missing module fails closed."""
    assert REAL_LAUNCHER_DIR.is_dir()
    target = tmp_path / "real-dst"
    target.mkdir()
    deploy.deploy_launcher(REAL_LAUNCHER_DIR, target)
    assert deploy.verify_deploy_parity(REAL_LAUNCHER_DIR, target) == []
    tmp_src = tmp_path / "tmp-src"
    shutil.copytree(
        REAL_LAUNCHER_DIR, tmp_src, ignore=shutil.ignore_patterns("__pycache__")
    )
    (tmp_src / "agy_docker" / "policy.py").unlink()
    tmp_dst = tmp_path / "tmp-dst"
    tmp_dst.mkdir()
    with pytest.raises(deploy.DeployParityError):
        deploy.deploy_launcher(tmp_src, tmp_dst)
    with pytest.raises(deploy.DeployParityError):
        deploy.verify_deploy_parity(tmp_src, tmp_dst)


def test_mmod_module_line_budgets() -> None:
    """docker_launcher modules and slot runtime stay within 300 lines."""
    pkg = _BRIDGE / "docker_launcher"
    files = [p for p in sorted(pkg.rglob("*.py")) if "__pycache__" not in p.parts]
    files.append(_BRIDGE / "agy_runtime" / "docker_slot_runtime.py")
    files.append(_BRIDGE / "agy_runtime" / "persistent_worker_adapter.py")
    assert files
    for path in files:
        assert path.is_file(), str(path)
        size = len(path.read_text(encoding="utf-8").splitlines())
        assert size <= _LIMIT, f"{path}: {size}"


def _numstat(base: str) -> list[tuple[str, int, int]] | None:
    proc = subprocess.run(
        ["git", "diff", "--numstat", base, "--", *_LEGACY],
        cwd=str(_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={**os.environ, "GIT_PAGER": "cat", "GIT_OPTIONAL_LOCKS": "0"},
    )
    if proc.returncode != 0:
        return None
    rows: list[tuple[str, int, int]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((parts[2], int(parts[0]), int(parts[1])))
    return rows


def test_legacy_files_do_not_grow() -> None:
    """server.py / persistent_run_hooks.py must not grow vs AGY_MMOD_BASE."""
    base = os.environ.get("AGY_MMOD_BASE", "").strip() or "HEAD"
    rows = _numstat(base)
    if rows is None:
        rows = _numstat("HEAD") or []
    for path, added, deleted in rows:
        assert added - deleted <= 0, f"{path}: +{added}/-{deleted}"
    for rel in _LEGACY:
        assert (_ROOT / rel).is_file()
