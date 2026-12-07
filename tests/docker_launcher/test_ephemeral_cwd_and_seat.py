"""Ephemeral read-only cwd, seat isolation and anti-recursion guards (W3-B2)."""
# pyright: reportMissingImports=false

from __future__ import annotations

import contextlib
import importlib
import json
import os
import pwd
import shutil
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, NoReturn

import pytest


def _find_root() -> Path:
    for cand in Path(__file__).resolve().parents:
        if (cand / "bridges" / "agy-bridge").is_dir():
            return cand
    return Path(__file__).resolve().parents[2]


_BRIDGE = _find_root() / "bridges" / "agy-bridge"
for _p in (_BRIDGE, _BRIDGE / "docker_launcher"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _pkg(name: str) -> ModuleType:
    for prefix in ("docker_launcher.agy_docker.", "agy_docker."):
        with contextlib.suppress(ImportError):
            return importlib.import_module(prefix + name)
    raise ImportError(name)


def _find_real_home() -> Any:
    for name in ("contracts", "paths", "policy", "dispatch", "launch"):
        with contextlib.suppress(ImportError):
            mod = _pkg(name)
            if hasattr(mod, "_real_home"):
                return mod._real_home
    raise ImportError("_real_home")


contracts = _pkg("contracts")
dispatch = _pkg("dispatch")
policy = _pkg("policy")
selection = _pkg("selection")
DK = contracts.DecisionKind
FR = contracts.FallbackReason
_ARGV = ["--version"]
_TOKEN = {
    "access_token": "tok",
    "refresh_token": "ref",
    "token_type": "Bearer",
    "expiry": 4102444800,
}


class _ExecSpy:
    """Records exec calls and fails loudly: no real docker / agy-cli.sh run."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any) -> NoReturn:
        self.calls.append(args)
        raise RuntimeError("exec must not be called")


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Iterator[_ExecSpy]:
    s = _ExecSpy()
    monkeypatch.setattr(dispatch.os, "execv", s)
    monkeypatch.setattr(dispatch.os, "execve", s)
    yield s


def _ro_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def _setup(
    tmp_path: Path, host_name: str = "agy-host.sh", **extra: str
) -> tuple[dict[str, str], Any, Path]:
    """Isolated env/config: fake real_home, provisioned slotA, image-id, host cli."""
    home = tmp_path / "home"
    kb = home / "work" / "knowledge-base"
    kb.mkdir(parents=True)
    host = tmp_path / "bin" / host_name
    host.parent.mkdir()
    host.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    host.chmod(0o700)
    env = {
        "HOME": str(home),
        "AGY_REAL_HOME": str(home),
        "AGY_HOST_CLI": str(host),
        "PATH": os.environ.get("PATH", ""),
    }
    env.update(extra)
    cfg = contracts.load_docker_config(env)
    _ro_dir(cfg.launch_root)
    # == launch_root / "docker-slots" / "slotA"
    slot_dir = _ro_dir(cfg.slots_root / "slotA")
    gemini = _ro_dir(slot_dir / ".gemini")
    token = gemini / "jetski-standalone-oauth-token"
    token.write_text(json.dumps(_TOKEN), encoding="utf-8")
    token.chmod(0o600)
    cli_slot = cfg.launch_root / "cli-slot"
    cli_slot.write_text("slotA\n", encoding="utf-8")
    cli_slot.chmod(0o600)
    image_id = cfg.launch_root / "image-id"
    image_id.write_text("agy:test\n", encoding="utf-8")
    image_id.chmod(0o600)
    # Reload: cfg.image is derived from image-id, which did not exist at first load.
    cfg = contracts.load_docker_config(env)
    assert selection.read_slot_snapshot(cfg).error_reason is FR.NONE
    return env, cfg, kb


def _log(cfg: Any) -> str:
    log = Path(cfg.dispatch_log)
    return log.read_text(encoding="utf-8") if log.is_file() else ""


def _assert_ephemeral(cfg: Any, cwd: Path) -> None:
    decision = policy.evaluate_policy(cfg, cwd, _ARGV)
    assert decision.kind is DK.DOCKER, (cwd, decision.reason, decision.detail)
    assert decision.mounts[0].writable is False
    assert decision.conv_dir is None
    assert decision.brain_dir is None


def test_ephemeral_ro_cel_runs_zc_and_light_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cfg, _ = _setup(tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path.resolve()))
    _assert_ephemeral(cfg, _ro_dir(tmp_path / "zc-agy-test" / "clean-cwd"))
    _assert_ephemeral(cfg, _ro_dir(tmp_path / "light-loop-test" / "cwd"))
    base = Path("/tmp").resolve() / "cel-runs"
    created = not base.exists()
    unique = base / f"pytest-ephem-{uuid.uuid4().hex[:8]}"
    try:
        _assert_ephemeral(cfg, _ro_dir(unique / "panel/r1"))
    finally:
        shutil.rmtree(unique, ignore_errors=True)
        if created:
            with contextlib.suppress(OSError):
                base.rmdir()


def test_nongit_dir_like_knowledge_base_not_ephemeral_and_refused_with_require_slot(
    tmp_path: Path, spy: _ExecSpy
) -> None:
    _, cfg, kb = _setup(tmp_path)
    decision = policy.evaluate_policy(cfg, kb, _ARGV)
    assert decision.kind is DK.HOST
    assert decision.reason is FR.CWD_INELIGIBLE
    env, cfg2, kb2 = _setup(tmp_path / "seat", AGY_DOCKER_REQUIRE_SLOT="1")
    assert dispatch.run_dispatch(_ARGV, cwd=kb2, env=env) == 126
    assert FR.SEAT_HOST_REFUSED.value in _log(cfg2)
    assert spy.calls == []


def test_adversarial_ephemeral_paths_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spy: _ExecSpy
) -> None:
    env, cfg, _ = _setup(tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path.resolve()))
    real_dir = _ro_dir(tmp_path / "real_dir")
    holder = _ro_dir(tmp_path / "zc-agy-sym")
    link = holder / "clean-cwd"
    link.symlink_to(real_dir)
    group_writable = tmp_path / "light-loop-gw" / "cwd"
    group_writable.mkdir(parents=True)
    group_writable.chmod(0o775)
    for cwd in (link, group_writable):
        decision = policy.evaluate_policy(cfg, cwd, _ARGV)
        assert decision.kind is DK.DENY, cwd
    assert dispatch.run_dispatch(_ARGV, cwd=group_writable, env=env) == 126
    bare = Path("/tmp").resolve() / "cel-runs"
    if bare.is_dir() and not bare.is_symlink():
        assert policy.evaluate_policy(cfg, bare, _ARGV).kind is not DK.DOCKER
    assert spy.calls == []


@pytest.mark.parametrize("require_slot", ["0", "1"])
def test_anti_recursion_refuses_agy_cli_sh_unconditionally(
    tmp_path: Path, spy: _ExecSpy, require_slot: str
) -> None:
    env, cfg, kb = _setup(
        tmp_path,
        host_name="agy-cli.sh",
        AGY_DOCKER_FROM_CLI="1",
        AGY_DOCKER_REQUIRE_SLOT=require_slot,
    )
    assert dispatch.run_dispatch(_ARGV, cwd=kb, env=env) == 126
    assert FR.RECURSION_REFUSED.value in _log(cfg)
    assert spy.calls == []


@pytest.mark.parametrize("case", ["mode_off", "empty_slot", "no_image"])
def test_require_slot_refuses_all_host_fallbacks(
    tmp_path: Path, spy: _ExecSpy, case: str
) -> None:
    extra = {"AGY_DOCKER_REQUIRE_SLOT": "1"}
    if case == "mode_off":
        extra["AGY_DOCKER_MODE"] = "off"
    env, cfg, kb = _setup(tmp_path, **extra)
    if case == "empty_slot":
        (cfg.launch_root / "cli-slot").write_text("", encoding="utf-8")
    if case == "no_image":
        (cfg.launch_root / "image-id").unlink()
    assert dispatch.run_dispatch(_ARGV, cwd=kb, env=env) == 126
    assert spy.calls == []


def test_real_home_ignores_zc_and_light_loop_under_tmpdir(tmp_path: Path) -> None:
    real_home = _find_real_home()
    expected = Path(pwd.getpwuid(os.getuid()).pw_dir)
    for name in ("zc-agy-123", "light-loop-456"):
        fake = f"/private/var/folders/xx/T/{name}"
        assert Path(real_home({"HOME": fake})) == expected
        explicit = {"HOME": fake, "AGY_REAL_HOME": str(tmp_path)}
        assert Path(real_home(explicit)) == tmp_path


def test_tmpdir_from_explicit_env_without_os_environ_mutation(
    tmp_path: Path,
) -> None:
    """F-001: TMPDIR is taken from the explicit env mapping, not os.environ."""
    tmpdir = str(tmp_path.resolve())
    environ_before = dict(os.environ)
    _, cfg, _ = _setup(tmp_path, TMPDIR=tmpdir)
    zc_cwd = _ro_dir(tmp_path / "zc-agy-explicit" / "clean-cwd")
    decision = policy.evaluate_policy(cfg, zc_cwd, _ARGV)
    assert decision.kind is DK.DOCKER, (decision.reason, decision.detail)
    assert decision.mounts[0].writable is False
    assert decision.conv_dir is None
    assert decision.brain_dir is None
    assert dict(os.environ) == environ_before


def test_group_writable_intermediate_parent_denied(tmp_path: Path) -> None:
    """F-002 / F-007: unsafe intermediate parent is rejected fail-closed."""
    _, cfg, _ = _setup(tmp_path, TMPDIR=str(tmp_path.resolve()))

    holder = tmp_path / "zc-agy-parentgw"
    holder.mkdir()
    holder.chmod(0o775)
    leaf = holder / "clean-cwd"
    leaf.mkdir()
    leaf.chmod(0o700)
    decision = policy.evaluate_policy(cfg, leaf, _ARGV)
    assert decision.kind is DK.DENY, (decision.reason, decision.detail)

    loop_holder = tmp_path / "light-loop-parentgw"
    loop_holder.mkdir()
    loop_holder.chmod(0o775)
    loop_cwd = loop_holder / "cwd"
    loop_cwd.mkdir()
    loop_cwd.chmod(0o700)
    loop_decision = policy.evaluate_policy(cfg, loop_cwd, _ARGV)
    assert loop_decision.kind is DK.DENY, (loop_decision.reason, loop_decision.detail)

    # Positive control: once the parent is tightened, the same leaf is accepted.
    holder.chmod(0o700)
    _assert_ephemeral(cfg, leaf)


def test_anti_recursion_catches_symlink_to_agy_cli_sh(
    tmp_path: Path, spy: _ExecSpy
) -> None:
    """F-003: a symlink alias resolving to agy-cli.sh is still refused."""
    env, cfg, kb = _setup(
        tmp_path, host_name="agy-cli.sh", AGY_DOCKER_FROM_CLI="1"
    )
    real_cli = tmp_path / "bin" / "agy-cli.sh"
    assert real_cli.is_file()
    alias = tmp_path / "bin" / "agy-alias"
    alias.symlink_to(real_cli)
    env = {**env, "AGY_HOST_CLI": str(alias), "AGY_DOCKER_FROM_CLI": "1"}
    assert dispatch.run_dispatch(_ARGV, cwd=kb, env=env) == 126
    assert FR.RECURSION_REFUSED.value in _log(cfg)
    assert spy.calls == []
