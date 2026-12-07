from __future__ import annotations

# pyright: reportMissingImports=false

import json
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bridges" / "agy-bridge"))

LEAVES = ("conversations", "brain", "implicit")


def _git_init(cwd: Path) -> None:
    cwd.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--quiet", str(cwd)],
        check=True,
        capture_output=True,
        timeout=15,
    )


def _slot(root: Path) -> Path:
    slot = root / "slots" / "c1"
    gemini = slot / ".gemini"
    gemini.mkdir(parents=True)
    slot.chmod(0o700)
    gemini.chmod(0o700)
    token = gemini / "jetski-standalone-oauth-token"
    token.write_text(
        json.dumps({"access_token": "synthetic-test-token"}),
        encoding="utf-8",
    )
    token.chmod(0o600)
    (gemini / "antigravity-oauth-token").symlink_to(token.name)
    return slot


def _environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, str]:
    launch_root = tmp_path / "launch"
    slot_dir = _slot(launch_root)
    slot_file = launch_root / "cli-slot"
    slot_file.write_text("c1\n", encoding="utf-8")
    values = {
        "BRIDGE_RUNTIME_STATE_ENABLED": "1",
        "BRIDGE_RUNTIME_STATE_ROOT": str(launch_root / "runtime-state"),
        "AGY_DOCKER_MODE": "auto",
        "AGY_DOCKER_IMAGE": "agy-sandbox:test",
        "AGY_DOCKER_SLOTS_ROOT": str(slot_dir.parent),
        "AGY_DOCKER_SLOT_FILE": str(slot_file),
        "AGY_DOCKER_LAUNCH_ROOT": str(launch_root),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


def _mounts(argv: Sequence[str]) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for index, value in enumerate(argv):
        if value != "--mount":
            continue
        assert index + 1 < len(argv), "Missing --mount value"
        fields: dict[str, str] = {}
        for field in argv[index + 1].split(","):
            key, _, content = field.partition("=")
            fields[key] = content
        target = fields.get("target", fields.get("dst", ""))
        assert target, f"Mount without a target: {fields}"
        assert target not in result, f"Duplicate mount target: {target}"
        result[target] = fields
    return result


def _source(mount: Mapping[str, str]) -> Path:
    value = mount.get("source", mount.get("src", ""))
    assert value, f"Mount without a source: {mount}"
    return Path(value)


def _assert_writable(mount: Mapping[str, str]) -> None:
    assert mount["type"] == "bind"
    assert "ro" not in mount
    assert mount.get("readonly", "false").lower() in {"false", "0"}


def _assert_readonly(mount: Mapping[str, str]) -> None:
    assert "ro" in mount or mount.get("readonly", "").lower() in {
        "",
        "true",
        "1",
    } and "readonly" in mount


def _argv(
    env: Mapping[str, str],
    cwd: Path,
    ephemeral_gemini: Path,
) -> tuple[list[str], str]:
    from docker_launcher.agy_docker.contracts import load_docker_config
    from docker_launcher.agy_docker.launch import (
        DockerArgvOptions,
        build_docker_argv,
    )
    from docker_launcher.agy_docker.policy import evaluate_policy

    ephemeral_gemini.mkdir(parents=True)
    cfg = load_docker_config(env=env)
    decision = evaluate_policy(cfg, cwd, ["agy"])
    assert decision.kind.value == "docker", decision
    argv = build_docker_argv(
        cfg,
        decision,
        "c1",
        ["agy"],
        DockerArgvOptions(container_gemini_dir=ephemeral_gemini),
    )
    return list(argv), str(cfg.container_home)


def _durable_sources(
    argv: Sequence[str],
    container_home: str,
    launch_root: Path,
) -> dict[str, Path]:
    mounts = _mounts(argv)
    sources: dict[str, Path] = {}
    for leaf in LEAVES:
        target = f"{container_home}/.gemini/antigravity-cli/{leaf}"
        assert target in mounts, f"VER-001: missing durable {leaf} mount"
        mount = mounts[target]
        _assert_writable(mount)
        source = _source(mount)
        relative = source.relative_to(launch_root / "runtime-state" / "v1")
        assert len(relative.parts) == 3
        assert relative.name == leaf
        sources[leaf] = source
    return sources


def test_expected_red_ephemeral_state_disappears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Execution on the frozen base remains unverified without a test runner.
    env = _environment(tmp_path, monkeypatch)
    cwd = tmp_path / "repo"
    _git_init(cwd)
    argv, home = _argv(env, cwd, tmp_path / "ephemeral-first")
    sources = _durable_sources(argv, home, Path(env["AGY_DOCKER_LAUNCH_ROOT"]))
    assert set(sources) == set(LEAVES)


def test_fixed_layout_preserves_leaf_mounts_across_restarts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from runtime_state.config import load_runtime_state_config

    env = _environment(tmp_path, monkeypatch)
    state_cfg = load_runtime_state_config(env=env)
    assert state_cfg.enabled is True
    cwd = tmp_path / "repo"
    _git_init(cwd)
    first = tmp_path / "ephemeral-first"
    second = tmp_path / "ephemeral-second"
    argv_one, home = _argv(env, cwd, first)
    argv_two, home_two = _argv(env, cwd, second)
    launch_root = Path(env["AGY_DOCKER_LAUNCH_ROOT"])
    sources_one = _durable_sources(argv_one, home, launch_root)
    sources_two = _durable_sources(argv_two, home_two, launch_root)
    assert sources_one == sources_two
    assert home == home_two
    for argv, ephemeral in ((argv_one, first), (argv_two, second)):
        mounts = _mounts(argv)
        assert _source(mounts[f"{home}/.gemini"]) == ephemeral
        _assert_writable(mounts[f"{home}/.gemini"])
        slot_mounts = [
            mount
            for mount in mounts.values()
            if _source(mount) == launch_root / "slots" / "c1"
        ]
        assert slot_mounts, "slot_home must remain mounted readonly"
        for mount in slot_mounts:
            _assert_readonly(mount)
    token = launch_root / "slots/c1/.gemini/jetski-standalone-oauth-token"
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
