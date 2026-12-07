"""VER-004: runtime state mounts, lease failures and persistent cleanup."""
# pyright: reportMissingImports=false

from __future__ import annotations

import io
import re
import sys
from collections.abc import Sequence
from contextlib import redirect_stderr
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

_TEST_DIR = Path(__file__).resolve().parent
_BRIDGE_DIR = _TEST_DIR.parent.parent / "bridges" / "agy-bridge"
for _import_path in (str(_TEST_DIR), str(_BRIDGE_DIR)):
    if _import_path not in sys.path:
        sys.path.insert(0, _import_path)

from docker_launcher.agy_docker import launch  # noqa: E402
from docker_launcher.agy_docker.contracts import DecisionKind, load_docker_config  # noqa: E402
from docker_launcher.agy_docker.policy import evaluate_policy  # noqa: E402
from test_launch_and_cleanup import (  # noqa: E402
    TOKEN,
    _REAL_POPEN,
    _git_init,
    _is_docker,
    _mkdir,
    _Proc,
    _setup_env,
)

LEAVES = frozenset({"conversations", "brain", "implicit"})


def _environment(tmp_path: Path, enabled: bool) -> tuple[dict[str, str], Path]:
    env = _setup_env(tmp_path)
    env["BRIDGE_RUNTIME_STATE_ENABLED"] = "1" if enabled else "0"
    env["AGY_DOCKER_TOKEN_GUARD"] = "snapshot"
    repo = _git_init(_mkdir(Path(env["AGY_REAL_HOME"]) / "projects/repo"))
    return env, repo


def _state_root(cfg: Any) -> Path:
    return cfg.runtime_state.root


def _mounts(cmd: Sequence[str]) -> list[dict[str, str]]:
    return [
        {
            str(key): str(item)
            for key, _, item in (
                field.partition("=") for field in value.split(",")
            )
        }
        for index, value in enumerate(cmd[1:], start=1)
        if cmd[index - 1] == "--mount"
    ]


def _capture(
    monkeypatch: pytest.MonkeyPatch,
    observer: Any,
) -> list[list[str]]:
    made: list[list[str]] = []

    def popen(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if not _is_docker(cmd):
            return _REAL_POPEN(cmd, *args, **kwargs)
        made.append(cmd)
        observer(_mounts(cmd))
        return _Proc()

    monkeypatch.setattr(launch.subprocess, "Popen", popen)
    return made


def _assert_readonly(mount: dict[str, str]) -> None:
    assert "readonly" in mount
    assert "rw" not in mount


def _assert_state_mounts(
    mounts: list[dict[str, str]], root: Path, home: str,
) -> list[Path]:
    state = [
        mount for mount in mounts
        if Path(mount.get("src", "/")).is_relative_to(root)
    ]
    assert len(state) == len(LEAVES)
    paths = [Path(mount["src"]) for mount in state]
    assert {path.name for path in paths} == LEAVES
    assert len({path.parent for path in paths}) == 1
    for mount, path in zip(state, paths, strict=True):
        relative = path.relative_to(root)
        assert len(relative.parts) == 4 and relative.parts[0] == "v1"
        for component in relative.parts[1:3]:
            assert component not in {".", ".."}
            assert re.fullmatch(r"[A-Za-z0-9_.-]+", component)
        assert mount["dst"] == f"{home}/.gemini/antigravity-cli/{path.name}"
        assert "readonly" not in mount
        assert path.is_dir()
    return paths


def _assert_home_mounts(
    mounts: list[dict[str, str]], slot_home: Path,
) -> Path:
    home_mount = next(m for m in mounts if m.get("src") == str(slot_home))
    _assert_readonly(home_mount)
    home = home_mount["dst"]
    overlay = next(m for m in mounts if m.get("dst") == f"{home}/.gemini")
    assert "readonly" not in overlay
    ephemeral = Path(overlay["src"])
    assert ephemeral.is_dir()
    assert ephemeral != slot_home / ".gemini"
    snapshots = [
        m for m in mounts
        if m.get("dst", "").endswith(("jetski-standalone-oauth-token", "antigravity-oauth-token"))
    ]
    assert snapshots
    assert any(m["dst"] == f"{home}/{TOKEN}" for m in snapshots)
    for mount in snapshots:
        _assert_readonly(mount)
        assert Path(mount["src"]).is_file()
        assert not Path(mount["src"]).is_relative_to(slot_home)
    return ephemeral


def test_runtime_state_mounts_ro_home_and_rw_leaves_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, repo = _environment(tmp_path, True)
    cfg = load_docker_config(env)
    root = _state_root(cfg)
    decision = evaluate_policy(cfg, repo, [])
    assert decision.kind is DecisionKind.DOCKER
    assert decision.slot_home is not None
    slot_home = decision.slot_home
    ephemeral: list[Path] = []
    persistent: list[Path] = []
    locks: list[Path] = []

    def observe(mounts: list[dict[str, str]]) -> None:
        ephemeral.append(_assert_home_mounts(mounts, slot_home))
        home = next(m["dst"] for m in mounts if m.get("src") == str(slot_home))
        persistent.extend(_assert_state_mounts(mounts, root, home))
        locks.extend(root.rglob(".lock"))
        assert locks and all(path.is_file() for path in locks)
        for leaf in persistent:
            (leaf / "preserved").write_text(leaf.name)

    made = _capture(monkeypatch, observe)
    assert launch.run_launcher(["--help"], cwd=repo, env=env) == 0
    assert len(made) == 1 and len(ephemeral) == 1
    assert not ephemeral[0].exists()
    assert root.is_dir()
    assert all(path.is_file() for path in locks)
    assert len(persistent) == len(LEAVES)
    for leaf in persistent:
        assert leaf.is_dir()
        assert (leaf / "preserved").read_text() == leaf.name


def test_add_dir_cannot_override_runtime_state_root(tmp_path: Path) -> None:
    env, repo = _environment(tmp_path, True)
    cfg = load_docker_config(env)
    root = _mkdir(_state_root(cfg))
    decision = evaluate_policy(cfg, repo, ["--add-dir", str(root)])
    assert decision.kind is DecisionKind.DENY


def test_state_lease_failure_exits_78_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, repo = _environment(tmp_path, True)
    acquire = Mock(side_effect=PermissionError("unsafe"))
    supervise = Mock(side_effect=AssertionError("_supervise must not be called"))
    monkeypatch.setattr(launch, "acquire_verified_state_lease", acquire)
    monkeypatch.setattr(launch, "_supervise", supervise)
    stderr = io.StringIO()
    with redirect_stderr(stderr):
        code = launch.run_launcher([], cwd=repo, env=env)
    assert code == 78
    assert "STATE_PATH_UNSAFE" in stderr.getvalue()
    acquire.assert_called_once()
    supervise.assert_not_called()


def test_runtime_state_disabled_preserves_legacy_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, repo = _environment(tmp_path, False)
    cfg = load_docker_config(env)
    root = _state_root(cfg)
    decision = evaluate_policy(cfg, repo, [])
    assert decision.kind is DecisionKind.DOCKER
    assert decision.slot_home is not None
    slot_home = decision.slot_home
    ephemeral: list[Path] = []
    assert not root.exists()

    def observe(mounts: list[dict[str, str]]) -> None:
        ephemeral.append(_assert_home_mounts(mounts, slot_home))
        assert not root.exists()
        assert not any(
            Path(mount.get("src", "/")).is_relative_to(root)
            for mount in mounts
        )

    made = _capture(monkeypatch, observe)
    assert launch.run_launcher(["--help"], cwd=repo, env=env) == 0
    assert len(made) == 1 and len(ephemeral) == 1
    assert not ephemeral[0].exists()
    assert not root.exists()
    assert not list(tmp_path.rglob("runtime-state"))
