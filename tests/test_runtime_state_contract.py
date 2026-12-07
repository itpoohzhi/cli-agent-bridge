# pyright: reportMissingImports=false, reportAttributeAccessIssue=false
from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge"))

LEAVES = ("conversations", "brain", "implicit")


def _identity(slot: str = "slot-a", generation: str = "generation-a"):
    from runtime_state.contracts import RuntimeStateIdentity

    return RuntimeStateIdentity(slot_name=slot, generation=generation)


def _config(root: Path):
    from runtime_state.config import load_runtime_state_config

    return load_runtime_state_config(
        env={
            "BRIDGE_RUNTIME_STATE_ENABLED": "1",
            "BRIDGE_RUNTIME_STATE_ROOT": str(root),
        },
    )


def _layout(root: Path, slot: str = "slot-a"):
    from runtime_state.layout import build_runtime_state_layout

    return build_runtime_state_layout(
        config=_config(root),
        identity=_identity(slot),
        container_home=Path("/home/agy"),
    )


def test_layout_projection(tmp_path: Path) -> None:
    from runtime_state.contracts import RuntimeStateIdentity, RuntimeStateLayout
    from runtime_state.layout import build_runtime_state_layout

    identity = RuntimeStateIdentity(slot_name="slot-a", generation="generation-a")
    config = _config(tmp_path / "runtime-state")
    layout = build_runtime_state_layout(
        config=config, identity=identity, container_home=Path("/home/agy"),
    )
    assert isinstance(layout, RuntimeStateLayout)
    assert tuple(spec.source.name for spec in layout.mount_specs) == LEAVES
    expected = {
        leaf: config.root / "v1" / identity.safe_slot / identity.safe_generation / leaf
        for leaf in LEAVES
    }
    assert dict(layout.reader_dirs) == expected
    for spec in layout.mount_specs:
        assert spec.source == expected[spec.source.name]
        assert spec.target == Path("/home/agy/.gemini/antigravity-cli") / spec.source.name
        assert spec.writable is True
    repeated = build_runtime_state_layout(
        config=config, identity=identity, container_home=Path("/home/agy"),
    )
    assert layout.storage_scope_key == repeated.storage_scope_key
    assert layout.layout_digest == repeated.layout_digest
    assert layout.storage_scope_key
    assert layout.layout_digest
    fields = {field.name for field in dataclasses.fields(identity)}
    assert not fields.intersection({"oauth_epoch", "access_token", "refresh_token"})


def test_storage_identity() -> None:
    from runtime_state.contracts import RuntimeStateIdentity

    identity = RuntimeStateIdentity(slot_name="../slot/a", generation="../../g:1")
    repeated = RuntimeStateIdentity(slot_name="../slot/a", generation="../../g:1")
    for value in (identity.safe_slot, identity.safe_generation):
        assert value not in {"", ".", ".."}
        assert "/" not in value and "\\" not in value
        assert Path(value).name == value
    assert identity == repeated
    assert identity.namespace == repeated.namespace
    assert identity.namespace != _identity("other", "../../g:1").namespace
    assert identity.namespace != _identity("../slot/a", "other").namespace
    assert _identity("a/b").namespace != _identity("a_b").namespace


def test_shared_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from runtime_state.config import load_runtime_state_config

    for key in tuple(os.environ):
        if key.startswith("BRIDGE_RUNTIME_STATE_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert load_runtime_state_config(env={}).enabled is False
    file_root = tmp_path / "file-root"
    config_file = tmp_path / "state.json"
    config_file.write_text(
        json.dumps({"enabled": True, "root": str(file_root), "mode": "live"}),
        encoding="utf-8",
    )
    env = {"BRIDGE_RUNTIME_STATE_CONFIG": str(config_file)}
    assert load_runtime_state_config(env=env).root == file_root
    env["BRIDGE_RUNTIME_STATE_ROOT"] = str(tmp_path / "env-root")
    assert load_runtime_state_config(env=env).root == tmp_path / "env-root"
    env["BRIDGE_RUNTIME_STATE_ENABLED"] = "0"
    assert load_runtime_state_config(env=env).enabled is False
    for overrides in (
        {"BRIDGE_RUNTIME_STATE_ROOT": "relative"},
        {"BRIDGE_RUNTIME_STATE_ROOT": "/"},
        {"BRIDGE_RUNTIME_STATE_SNAPSHOT_RW": "true"},
        {"BRIDGE_RUNTIME_STATE_MODE": "off"},
    ):
        invalid = {
            "BRIDGE_RUNTIME_STATE_ENABLED": "1",
            "BRIDGE_RUNTIME_STATE_ROOT": str(tmp_path / "valid-root"),
            **overrides,
        }
        with pytest.raises(ValueError):
            load_runtime_state_config(env=invalid)


def test_disabled_no_effects(tmp_path: Path) -> None:
    from runtime_state.config import load_runtime_state_config
    from runtime_state.layout import build_runtime_state_layout

    root = tmp_path / "runtime-state"
    config = load_runtime_state_config(
        env={"BRIDGE_RUNTIME_STATE_ENABLED": "0", "BRIDGE_RUNTIME_STATE_ROOT": str(root)},
    )
    layout = build_runtime_state_layout(
        config=config, identity=_identity(), container_home=Path("/home/agy"),
    )
    assert not layout.mount_specs
    assert not layout.reader_dirs
    assert not root.exists()
    root.symlink_to(tmp_path / "missing", target_is_directory=True)
    build_runtime_state_layout(
        config=config, identity=_identity(), container_home=Path("/home/agy"),
    )
    assert root.is_symlink()
    assert not (tmp_path / "missing").exists()


def test_cli_profile() -> None:
    from docker_launcher.agy_docker.state_profile import (
        AGY_CLI_STATE_PROFILE,
        verify_state_profile,
    )

    profile = AGY_CLI_STATE_PROFILE
    verify_state_profile(profile)
    assert profile.leaves == LEAVES
    assert Path(profile.target_subdir) == Path(".gemini/antigravity-cli")
    for excluded in (
        "jetski-standalone-oauth-token", "antigravity-oauth-token", "logs", "log",
    ):
        assert excluded not in profile.leaves


def test_guard_lease(tmp_path: Path) -> None:
    from runtime_state.fd_walk import open_verified_dir
    from runtime_state.filesystem import acquire_runtime_state_lease

    root = tmp_path / "runtime-state"
    root.mkdir(mode=0o700)
    with open_verified_dir(root) as verified:
        descriptors = tuple(verified._fds)
        assert descriptors
        assert os.fstat(descriptors[0]).st_ino == Path("/").stat().st_ino
        assert os.fstat(descriptors[-1]).st_ino == root.stat().st_ino
    for descriptor in descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)
    lease = acquire_runtime_state_lease(_layout(root))
    descriptors = tuple(lease._fds)
    assert descriptors
    lock_path = root / "v1" / _identity().safe_slot / _identity().safe_generation / ".lock"
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
    with lock_path.open("rb") as contender:
        with pytest.raises(BlockingIOError):
            fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    lease.release()
    for descriptor in descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)
    with acquire_runtime_state_lease(_layout(root)) as second:
        second_descriptors = tuple(second._fds)
    for descriptor in second_descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)


def test_policy_assembly(tmp_path: Path) -> None:
    from docker_launcher.agy_docker.state_runtime import assemble_runtime_state_plan

    layout = _layout(tmp_path / "runtime-state")
    plan = assemble_runtime_state_plan(layout)
    assert len(plan.mount_specs) == len(LEAVES)
    for state_spec, mount in zip(layout.mount_specs, plan.mount_specs, strict=True):
        assert mount.source == state_spec.source
        assert mount.target == state_spec.target
        assert mount.readonly is False
    assert plan.layout == layout
    assert plan.storage_scope_key == layout.storage_scope_key
    with pytest.raises((dataclasses.FrozenInstanceError, AttributeError)):
        setattr(plan, "storage_scope_key", "changed")


def test_config_ingress(tmp_path: Path) -> None:
    from docker_launcher.agy_docker.contracts import load_docker_config

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{", encoding="utf-8")
    for extra in (
        {"BRIDGE_RUNTIME_STATE_CONFIG": str(malformed)},
        {"BRIDGE_RUNTIME_STATE_ROOT": "relative"},
        {"BRIDGE_RUNTIME_STATE_ROOT": "/"},
    ):
        with pytest.raises(ValueError):
            load_docker_config(env={"BRIDGE_RUNTIME_STATE_ENABLED": "1", **extra})


def test_policy_layout_projection(tmp_path: Path) -> None:
    from docker_launcher.agy_docker.policy import evaluate_policy
    from docker_launcher.agy_docker.selection import select_slot
    from docker_launcher.agy_docker.contracts import load_docker_config
    slot = tmp_path / "launch/docker-slots/slot-a"
    (slot / ".gemini").mkdir(parents=True)
    slot.chmod(0o700)
    (slot / ".gemini").chmod(0o700)
    (slot / ".gemini/jetski-standalone-oauth-token").write_text('{"access_token":"synthetic"}', encoding="utf-8")
    (slot / ".gemini/jetski-standalone-oauth-token").chmod(0o600)
    repo = tmp_path / "repo"
    repo.mkdir()
    assert os.spawnvp(os.P_WAIT, "git", ["git", "init", "--quiet", str(repo)]) == 0
    cfg = load_docker_config(env={"AGY_DOCKER_LAUNCH_ROOT": str(tmp_path / "launch"), "AGY_DOCKER_IMAGE": "agy-sandbox:test", "AGY_DOCKER_MODE": "auto", "BRIDGE_RUNTIME_STATE_ENABLED": "1", "BRIDGE_RUNTIME_STATE_ROOT": str(tmp_path / "runtime-state")})
    selection = select_slot(cfg, "slot-a")
    decision = evaluate_policy(cfg, repo, ["agy"], snapshot=selection)
    assert (plan := decision.runtime_state_plan) == selection.runtime_state_plan
    assert plan is not None
    assert plan.layout.layout_digest in decision.process_identity
    assert cfg.runtime_state.config_digest in decision.process_identity
    with pytest.raises((dataclasses.FrozenInstanceError, AttributeError)):
        setattr(plan, "layout", None)


def test_bridge_projection(tmp_path: Path) -> None:
    from agy_runtime import docker_slot_runtime
    from agy_runtime import session_resume_adapter

    layout = _layout(tmp_path / "runtime-state")
    assert docker_slot_runtime.runtime_state_reader_dirs(layout) == layout.reader_dirs
    assert session_resume_adapter.runtime_state_reader_dirs(layout) == layout.reader_dirs


def test_session_storage_scope(tmp_path: Path) -> None:
    from agy_runtime import session_resume_adapter

    baseline = _layout(tmp_path / "one")
    changed_root = _layout(tmp_path / "two")
    changed_slot = _layout(tmp_path / "one", "slot-b")
    changed_layout = dataclasses.replace(baseline, layout_digest="synthetic-new-layout")
    assert session_resume_adapter.can_reuse_runtime_state(baseline, baseline)
    for candidate in (changed_root, changed_slot, changed_layout):
        assert not session_resume_adapter.can_reuse_runtime_state(baseline, candidate)


def test_shared_bundle_manifest(tmp_path: Path) -> None:
    from docker_launcher.agy_docker import bundle_sources
    from docker_launcher.agy_docker.deploy import (
        collect_source_files, deploy_launcher, verify_deploy_parity,
    )

    manifest = bundle_sources.build_bundle_manifest()
    entries = [entry for entry in manifest if entry.path.startswith("runtime_state/")]
    assert entries
    paths = {entry.path for entry in entries}
    for module in ("__init__", "config", "contracts", "layout", "fd_walk", "filesystem"):
        assert f"runtime_state/{module}.py" in paths
    assert collect_source_files()
    destination = tmp_path / "bundle"
    deploy_launcher(destination)
    verify_deploy_parity(destination)
    for entry in entries:
        bundled = destination / entry.path
        assert bundled.is_file()
        assert hashlib.sha256(bundled.read_bytes()).hexdigest() == entry.sha256
        assert stat.S_IMODE(bundled.stat().st_mode) == entry.mode
    for entry in manifest:
        assert "runtime-state/" not in entry.path
        assert "oauth-token" not in entry.path
        assert not entry.path.endswith(".lock")
