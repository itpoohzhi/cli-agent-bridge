"""Deploy parity and M-MOD line-budget guards for the docker launcher."""
# pyright: reportMissingImports=false

from __future__ import annotations

import contextlib
import importlib
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from docker_launcher.agy_docker import slot_publish as sp, token_guard as tg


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
_EXEC = ("agy-docker-dispatch.sh", "agy-docker-launcher", "dispatch_main.py", "launch_main.py")
_REQUIRED_MODULES = ("__init__.py", "audit.py", "bundle_sources.py", "cleanup.py", "contracts.py", "deploy.py", "dispatch.py", "egress.py", "ephemeral_cwd.py", "launch.py", "oauth_client.py", "paths.py", "policy.py", "selection.py", "slot_keepalive.py", "slot_publish.py", "state_profile.py", "state_runtime.py", "token_guard.py", "token_guard_runtime.py")
_RUNTIME_MODULES = ("__init__.py", "config.py", "contracts.py", "fd_walk.py", "filesystem.py", "layout.py")
_LEGACY = ("bridges/agy-bridge/server.py", "bridges/agy-bridge/agy_runtime/persistent_run_hooks.py")
_LIMIT = 300


def _source(root: Path) -> Path:
    repo = root / "repo"
    src = repo / "bridges" / "agy-bridge" / "docker_launcher"
    pkg = src / "agy_docker"
    pkg.mkdir(parents=True)
    for name in _EXEC:
        (src / name).write_text(f"#!/bin/sh\n# {name}\nexit 0\n", encoding="utf-8")
    for name in _REQUIRED_MODULES:
        body = '"""pkg"""\n' if name == "__init__.py" else "VALUE = 1\n"
        (pkg / name).write_text(body, encoding="utf-8")
    rs = repo / "runtime_state"
    rs.mkdir()
    for name in _RUNTIME_MODULES:
        (rs / name).write_text('"""Runtime state fixture."""\n', encoding="utf-8")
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
    assert set(digests) >= set(deploy.collect_source_files(src))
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
    shutil.copytree(REAL_LAUNCHER_DIR, tmp_src, ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_src / "agy_docker" / "policy.py").unlink()
    tmp_dst = tmp_path / "tmp-dst"
    tmp_dst.mkdir()
    with pytest.raises(deploy.DeployParityError):
        deploy.deploy_launcher(tmp_src, tmp_dst)
    with pytest.raises(deploy.DeployParityError):
        deploy.verify_deploy_parity(tmp_src, tmp_dst)


def test_deployed_bundle_imports_runtime_state_outside_checkout(tmp_path: Path) -> None:
    """VER-014: runtime_state imports from the deployed standalone bundle."""
    bundle = tmp_path / "bundle"
    deploy.deploy_launcher(REAL_LAUNCHER_DIR, bundle)
    proc = subprocess.run(
        [sys.executable, "-c", "import runtime_state; print(runtime_state.__file__)"], cwd=tmp_path, env={"PYTHONPATH": str(bundle)}, capture_output=True, text=True, check=True, timeout=60)
    assert proc.stdout.strip().startswith(str(bundle))
    assert Path(proc.stdout.strip()).is_relative_to(bundle)


def test_mmod_module_line_budgets() -> None:
    """Launcher, runtime state and slot runtime obey their module budgets."""
    pkg = _BRIDGE / "docker_launcher"
    files = [p for p in sorted(pkg.rglob("*.py")) if "__pycache__" not in p.parts]
    files.extend(_BRIDGE / "agy_runtime" / name for name in ("docker_slot_runtime.py", "persistent_worker_adapter.py"))
    runtime = _ROOT / "runtime_state"
    files.extend(sorted(runtime.glob("*.py")))
    assert all((runtime / name).is_file() for name in _RUNTIME_MODULES)
    limits = {"state_profile.py": 120, "state_runtime.py": 200, "bundle_sources.py": 200, "deploy.py": 200, "persistent_worker_adapter.py": 332}
    assert files
    for path in files:
        assert path.is_file(), str(path)
        limit = limits.get(path.name, _LIMIT)
        if path.parent == runtime:
            limit = 20 if path.name == "__init__.py" else 200
        size = len(path.read_text(encoding="utf-8").splitlines())
        assert size <= limit, f"{path}: {size} > {limit}"


def _numstat(base: str) -> list[tuple[str, int, int]] | None:
    proc = subprocess.run(
        ["git", "diff", "--numstat", base, "--", *_LEGACY], cwd=str(_ROOT), capture_output=True, text=True, check=False, timeout=60, env={**os.environ, "GIT_PAGER": "cat", "GIT_OPTIONAL_LOCKS": "0"})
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


def _assert_slot_unsafe(fn: Any, *args: Any) -> None:
    with pytest.raises(ValueError, match="SLOT_UNSAFE"):
        fn(*args)


def _mmod_slot(root: Path) -> tuple[Path, Path, Path]:
    s = root / "slot1"
    cli = s / ".gemini/antigravity-cli"
    cli.mkdir(parents=True)
    for path in (s, s / ".gemini", cli):
        path.chmod(0o700)
    token, alias = s / ".gemini/jetski-standalone-oauth-token", cli / "antigravity-oauth-token"
    _ = token.write_text('{"a":1}'), token.chmod(0o600), alias.symlink_to("../jetski-standalone-oauth-token")
    return s, token, alias


def _mmod_stat(st: Any, field: str) -> Any:
    return SimpleNamespace(**{k: getattr(st, k) + (k == field) for k in dir(st) if k.startswith("st_")})


def _mmod_config(root: Path) -> SimpleNamespace:
    return SimpleNamespace(slots_dir=root, conv_dir=root / "conversations", brain_dir=root / "brain")


def _mmod_error(code: int, fn: Any, *args: Any) -> None:
    with pytest.raises(sp.PublishError) as error:
        fn(*args)
    assert code in vars(error.value).values()


def test_token_guard_surface_and_toctou_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vanished = SimpleNamespace(name=".slot-publish-1", stat=lambda **k: (_ for _ in ()).throw(FileNotFoundError()))
    assert tg._entry_stat(vanished) is None
    pytest.raises(FileNotFoundError, tg._entry_stat, SimpleNamespace(name="other", stat=vanished.stat))
    _assert_slot_unsafe(tg._check_alias, SimpleNamespace(name="x", is_symlink=lambda: False), 0)
    s, token, alias = _mmod_slot(tmp_path)
    assert tg.check_slot(cfg := _mmod_config(tmp_path), "slot1") is None
    _ = alias.unlink(), alias.symlink_to("../wrong")
    _assert_slot_unsafe(tg.check_slot, cfg, "slot1")
    _ = alias.unlink(), alias.symlink_to("../jetski-standalone-oauth-token")
    (badlink := s / ".gemini/badlink").symlink_to("x")
    _assert_slot_unsafe(tg.check_slot, cfg, "slot1")
    _ = badlink.unlink(), token.unlink(), os.mkfifo(token, 0o600)
    _assert_slot_unsafe(tg.check_slot, cfg, "slot1")
    _ = token.unlink(), token.write_text('{"a":1}'), token.chmod(0o600)
    real_fstat = os.fstat
    for field in ("st_ino", "st_dev"):
        reg: list[int] = []
        monkeypatch.setattr(tg.os, "fstat", lambda fd: (_mmod_stat(st := real_fstat(fd), field if stat.S_ISREG(st.st_mode) and (reg.append(fd) or len(reg) == 2) else "")))
        _assert_slot_unsafe(tg.check_slot, cfg, "slot1")


def test_token_guard_sweep_and_slot_home_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ = (root := tmp_path / "snaps").mkdir(0o700), (root / "other-dir").mkdir(), (root / "snap-999999-f").write_text("x"), (root / "snap-999999-l").symlink_to("other-dir")
    for suffix in ("fifo", "uid"):
        _ = (d := root / f"snap-999999-{suffix}").mkdir(0o700), os.mkfifo(d / ".lock", 0o600) if suffix == "fifo" else (d / ".lock").touch(mode=0o600)
    real_open, real_close, real_fstat = os.open, os.close, os.fstat
    opened: list[tuple[int, str]] = []
    closed: list[int] = []
    monkeypatch.setattr(tg.os, "open", lambda path, *a, **k: (opened.append((fd := real_open(path, *a, **k), str(path))), fd)[1])
    monkeypatch.setattr(tg.os, "close", lambda fd: (closed.append(fd), real_close(fd))[1])
    monkeypatch.setattr(tg.os, "fstat", lambda fd: _mmod_stat(real_fstat(fd), "st_uid" if dict(opened).get(fd, "").endswith("snap-999999-uid/.lock") else ""))
    tg.sweep_stale(root)
    for name in ("other-dir", "snap-999999-f", "snap-999999-l", "snap-999999-fifo", "snap-999999-uid"):
        assert (root / name).exists()
    monkeypatch.setattr(tg.os, "fstat", real_fstat)
    valid_slot, _, _alias = _mmod_slot(tmp_path)
    opened.clear()
    monkeypatch.setattr(tg.os, "fsync", lambda *_a: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError, match="disk"):
        tg.create_snapshot(valid_slot, root)
    assert any(path.endswith(".lock") and fd in closed for fd, path in opened)
    assert tg._slot_home(cfg := _mmod_config(tmp_path), "slot1") == valid_slot
    for bad in (".", "..", "a/b"):
        _assert_slot_unsafe(tg._slot_home, cfg, bad)


def test_slot_publish_edge_and_lock_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _mmod_error(74, sp.absolute_path, Path("a/../b"))
    with contextlib.ExitStack() as st:
        _mmod_error(74, sp.parent_fd, st, Path("/"))
        for value in ("bad", "inf", "-1"):
            monkeypatch.setenv("AGY_SLOT_PUBLISH_LOCK_TIMEOUT_S", value)
            _mmod_error(74, sp._lock_timeout_s)
        monkeypatch.delenv("AGY_SLOT_PUBLISH_LOCK_TIMEOUT_S")
        _ = (d := tmp_path / "p").mkdir(0o700), os.mkfifo(d / ".lock", 0o600)
        _mmod_error(74, sp.acquire_lock, st, d)
    _ = _mmod_error(65, sp._validate_json, b"[]", "state"), _mmod_error(65, sp._validate_json, b"{}", "token")
    assert sp._validate_json(b"{}", "state") == b"{}"


def test_slot_publish_read_and_write_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ = (d := tmp_path / "rw").mkdir(0o700), (s_ok := d / "s.json").write_text("{}"), s_ok.chmod(0o640)
    _ = os.mkfifo(d / "f", 0o600), (d / "e").touch(), (d / "big").write_bytes(b"x" * 65537)
    with contextlib.ExitStack() as st:
        assert sp.read_source(st, s_ok, "state") == b"{}"
        for path, kind, code in ((s_ok, "token", 74), (d / "f", "state", 74), (d / "e", "state", 65), (d / "big", "state", 65)):
            _mmod_error(code, sp.read_source, st, path, kind)
        _ = s_ok.chmod(0o600), monkeypatch.setattr(sp.os, "read", lambda *_a: b"")
        _mmod_error(65, sp.read_source, st, s_ok, "state")
    monkeypatch.setattr(sp.os, "write", lambda *_a: 0)
    _mmod_error(74, sp.write_all, 1, b"x")
