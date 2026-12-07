from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge")
)

from agy_runtime.session_resume_adapter import can_reuse_runtime_state  # noqa: E402
from docker_launcher.agy_docker.state_profile import verify_state_profile  # noqa: E402
from runtime_state import fd_walk, filesystem  # noqa: E402
from runtime_state.config import load_runtime_state_config  # noqa: E402
from runtime_state.contracts import (  # noqa: E402
    RuntimeStateConfig,
    RuntimeStateIdentity,
    RuntimeStateLayout,
    RuntimeStateProfile,
)
from runtime_state.layout import build_runtime_state_layout  # noqa: E402


@pytest.fixture(autouse=True)
def _trust_fixture_ancestors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Allow fixture ancestors such as /tmp; verify every tested directory."""
    original = fd_walk.verify_directory
    ancestors = {
        parent: fd_walk.DirStamp(metadata.st_dev, metadata.st_ino)
        for parent in tmp_path.parents
        for metadata in (parent.stat(),)
    }

    def verify(fd: int, path: Path) -> fd_walk.DirStamp:
        expected = ancestors.get(path)
        if expected is None:
            return original(fd, path)
        metadata = os.fstat(fd)
        actual = fd_walk.DirStamp(metadata.st_dev, metadata.st_ino)
        if actual != expected:
            raise PermissionError("Fixture ancestor identity changed")
        return actual

    monkeypatch.setattr(fd_walk, "verify_directory", verify)
    monkeypatch.setattr(filesystem, "verify_directory", verify)


def _layout(root: Path) -> RuntimeStateLayout:
    config = RuntimeStateConfig(enabled=True, root=root)
    identity = RuntimeStateIdentity(
        slot_name="synthetic-slot",
        generation="synthetic-generation",
        config_digest=config.config_digest,
    )
    return build_runtime_state_layout(config, identity, Path("/home/synthetic"))


def _assert_directory_rejected(path: Path) -> None:
    with pytest.raises(OSError):
        with fd_walk.open_verified_dir(path):
            pytest.fail("An untrusted directory was accepted")


def test_open_verified_dir_rejects_symlinks_and_writable_dirs(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    child = target / "child"
    child.mkdir(mode=0o700)
    with fd_walk.open_verified_dir(child):
        pass

    leaf_link = tmp_path / "leaf-link"
    leaf_link.symlink_to(child, target_is_directory=True)
    _assert_directory_rejected(leaf_link)

    intermediate_link = tmp_path / "intermediate-link"
    intermediate_link.symlink_to(target, target_is_directory=True)
    _assert_directory_rejected(intermediate_link / "child")

    writable = tmp_path / "writable"
    writable.mkdir(mode=0o700)
    writable.chmod(0o722)
    try:
        with pytest.raises(PermissionError):
            with fd_walk.open_verified_dir(writable):
                pytest.fail("A writable directory was accepted")
    finally:
        writable.chmod(0o700)


def _install_poisoned_lock(lock: Path, kind: str) -> None:
    if kind == "fifo":
        os.mkfifo(lock, mode=0o600)
        return
    target = lock.parent / "synthetic-lock-target"
    target.write_bytes(b"synthetic lock")
    target.chmod(0o600)
    if kind == "symlink":
        lock.symlink_to(target)
    else:
        os.link(target, lock)
        assert lock.stat().st_nlink > 1


def test_acquire_lease_rejects_symlink_hardlink_and_fifo_lock(
    tmp_path: Path,
) -> None:
    for kind in ("symlink", "hardlink", "fifo"):
        layout = _layout(tmp_path / kind)
        with filesystem.acquire_runtime_state_lease(layout, blocking=False):
            pass
        generation = dict(layout.reader_dirs)["conversations"].parent
        lock = generation / ".lock"
        lock.unlink()
        _install_poisoned_lock(lock, kind)
        with pytest.raises(OSError):
            with filesystem.acquire_runtime_state_lease(layout, blocking=False):
                pytest.fail(f"A {kind} lock granted a lease")


def test_profile_rejects_oauth_and_token_names() -> None:
    verify_state_profile(RuntimeStateProfile())
    for name in (
        "jetski-standalone-oauth-token",
        "antigravity-oauth-token",
        "logs",
        "..",
    ):
        profile = RuntimeStateProfile(leaves=("conversations", name))
        with pytest.raises(ValueError):
            verify_state_profile(profile)


def test_malformed_config_and_poisoned_reuse_rejected(tmp_path: Path) -> None:
    root = tmp_path / "runtime-state"
    env = {
        "BRIDGE_RUNTIME_STATE_ENABLED": "1",
        "BRIDGE_RUNTIME_STATE_ROOT": str(root),
    }
    malformed = (
        {"BRIDGE_RUNTIME_STATE_SNAPSHOT_RW": "true"},
        {"BRIDGE_RUNTIME_STATE_MODE": "off"},
        {"BRIDGE_RUNTIME_STATE_ROOT": "relative-runtime-state"},
    )
    for overrides in malformed:
        with pytest.raises(ValueError):
            load_runtime_state_config(env={**env, **overrides})

    layout = _layout(root)
    assert can_reuse_runtime_state(layout, layout)
    poisoned = (
        replace(layout, root=tmp_path / "other-root"),
        replace(
            layout,
            identity=replace(layout.identity, slot_name="another-synthetic-slot"),
        ),
        replace(layout, storage_scope_key="synthetic-wrong-scope"),
        replace(layout, layout_digest="synthetic-wrong-layout"),
    )
    for candidate in poisoned:
        assert can_reuse_runtime_state(layout, candidate) is False
