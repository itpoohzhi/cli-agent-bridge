# pyright: reportMissingImports=false
"""RATCHET-CONV-001: persistent conversations/brain mounts of the Docker launcher."""

from __future__ import annotations

import dataclasses
import fcntl
import importlib
import json
import os
import pkgutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from docker_launcher.agy_docker import contracts, launch, policy

_ARGV = ["-p", "hi"]
_TOKEN = {
    "access_token": "tok",
    "refresh_token": "ref",
    "token_type": "Bearer",
    "expiry": 4102444800,
}
_IMAGE = "agy:test"
_REQUIRED_ENV = (
    "AGY_LAUNCH_ROOT",
    "AGY_BRIDGE_ROOT",
    "AGY_REAL_HOME",
    "HOME",
    "AGY_DOCKER_IMAGE",
    "AGY_DOCKER_SKIP_KEEPALIVE",
    "AGY_DOCKER_TOKEN_GUARD",
)


@dataclasses.dataclass
class Slot:
    repo: Path
    launch_root: Path
    slot_home: Path
    token: Path
    env: dict[str, str]

    @property
    def cli(self) -> Path:
        return self.slot_home / ".gemini" / "antigravity-cli"

    @property
    def conv(self) -> Path:
        return self.cli / "conversations"

    @property
    def brain(self) -> Path:
        return self.cli / "brain"


def _setup_slot(tmp_path: Path) -> Slot:
    root = tmp_path.resolve()
    real_home = root / "home"
    launch_root = root / "launch"
    bridge_root = root / "bridge"
    slots_root = launch_root / "docker-slots"
    slot_home = slots_root / "slotA"
    gemini = slot_home / ".gemini"
    cli = gemini / "antigravity-cli"
    cli.mkdir(parents=True)
    bridge_root.mkdir()
    launch_root.chmod(0o700)
    slots_root.chmod(0o700)
    # token_guard._private requires S_IMODE == 0o700 for all three directories.
    slot_home.chmod(0o700)
    gemini.chmod(0o700)
    cli.chmod(0o700)
    token = gemini / "jetski-standalone-oauth-token"
    token.write_text(json.dumps(_TOKEN), encoding="utf-8")
    token.chmod(0o600)
    (cli / "antigravity-oauth-token").symlink_to("../jetski-standalone-oauth-token")
    cli_slot = launch_root / "cli-slot"
    cli_slot.write_text("slotA\n", encoding="utf-8")
    cli_slot.chmod(0o600)
    image_id = launch_root / "image-id"
    image_id.write_text(_IMAGE + "\n", encoding="utf-8")
    image_id.chmod(0o600)
    repo = real_home / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(real_home),
        "AGY_REAL_HOME": str(real_home),
        "AGY_LAUNCH_ROOT": str(launch_root),
        "AGY_DOCKER_LAUNCH_ROOT": str(launch_root),
        "AGY_DOCKER_SLOTS_ROOT": str(slots_root),
        "AGY_BRIDGE_ROOT": str(bridge_root),
        "AGY_DOCKER_IMAGE": _IMAGE,
        "AGY_DOCKER_SKIP_KEEPALIVE": "1",
        "AGY_DOCKER_TOKEN_GUARD": "snapshot",
    }
    for key in _REQUIRED_ENV:
        assert key in env, key
    assert env["AGY_DOCKER_SKIP_KEEPALIVE"] == "1"
    assert env["AGY_DOCKER_TOKEN_GUARD"] == "snapshot"
    return Slot(repo=repo, launch_root=launch_root, slot_home=slot_home, token=token, env=env)


def _apply(mp: pytest.MonkeyPatch, slot: Slot) -> None:
    for key in ("AGY_DOCKER_EPHEMERAL_STATE", "AGY_DOCKER_REQUIRE_SLOT", "AGY_DOCKER_FROM_CLI"):
        mp.delenv(key, raising=False)
    for key, value in slot.env.items():
        mp.setenv(key, value)
    mp.chdir(slot.repo)


class _FakeProc:
    returncode = 0
    pid = 4242
    stdout = None
    stderr = None

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def poll(self) -> int:
        return 0

    def communicate(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        return "", ""

    def terminate(self) -> None:
        return None

    def kill(self) -> None:
        return None

    def __enter__(self) -> _FakeProc:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def _fake_docker(
    mp: pytest.MonkeyPatch, on_run: Callable[[], None] | None = None
) -> list[list[str]]:
    """Replace Popen for `docker` only (never runs real docker); other commands pass through."""
    real: Any = subprocess.Popen
    calls: list[list[str]] = []

    def popen(argv: Any, *args: Any, **kwargs: Any) -> Any:
        items = [str(argv)] if isinstance(argv, (str, bytes)) else [str(x) for x in argv]
        if items and Path(items[0]).name != "docker":
            return real(argv, *args, **kwargs)
        calls.append(items)
        if "run" in items and on_run is not None:
            on_run()
        return _FakeProc()

    mp.setattr(subprocess, "Popen", popen)
    return calls


def _runs(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if "run" in c]


def _mounts(argv: list[str]) -> list[str]:
    flags = ("-v", "--volume", "--mount")
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a in flags]


def _field(mount: str, key: str) -> str:
    """Value of `key=` in a `type=bind,src=...,dst=...[,readonly]` mount spec ('' if absent)."""
    prefix = f"{key}="
    for part in mount.split(","):
        if part.startswith(prefix):
            return part[len(prefix) :]
    return ""


def _has(mounts: list[str], src: Path, mode: str) -> bool:
    if mode == "rw":
        return any(f"src={src}," in m and ",readonly" not in m for m in mounts)
    if mode == "ro":
        return any(f"src={src}," in m and m.endswith(",readonly") for m in mounts)
    raise AssertionError(f"unknown mount mode: {mode}")


def test_persistent_mounts_wired_and_token_stays_ro(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = _setup_slot(tmp_path)
    _apply(monkeypatch, slot)

    def container_writes() -> None:
        assert slot.conv.is_dir()
        assert slot.brain.is_dir()
        (slot.conv / "turn1.db").write_bytes(b"db")

    calls = _fake_docker(monkeypatch, container_writes)
    assert launch.run_launcher(_ARGV, cwd=slot.repo, env=slot.env) == 0
    runs = _runs(calls)
    assert len(runs) == 1
    mounts = _mounts(runs[0])
    assert _has(mounts, slot.conv, "rw")
    assert _has(mounts, slot.brain, "rw")
    assert _has(mounts, slot.slot_home, "ro")
    sources = [_field(m, "src") for m in mounts]
    assert str(slot.token) not in sources
    assert str(slot.cli) not in sources
    ro_token_dests = [
        _field(m, "dst")
        for m in mounts
        if m.endswith(",readonly") and "token" in _field(m, "dst")
    ]
    assert ro_token_dests
    assert (slot.conv / "turn1.db").read_bytes() == b"db"


def test_ephemeral_mode_skips_persistent_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = _setup_slot(tmp_path)
    _apply(monkeypatch, slot)
    env = {**slot.env, "AGY_DOCKER_EPHEMERAL_STATE": "1"}
    cfg = contracts.load_docker_config(env)
    decision = policy.evaluate_policy(cfg, slot.repo, _ARGV)
    assert isinstance(decision, contracts.PolicyDecision)
    assert decision.conv_dir is None
    assert decision.brain_dir is None
    argv = launch.build_docker_argv(
        cfg, decision, "agy-test", _ARGV, container_gemini_dir=tmp_path / "gem"
    )
    dests = " ".join(_field(m, "dst") for m in _mounts(argv))
    assert "conversations" not in dests
    assert "brain" not in dests


@pytest.mark.parametrize("missing", ["brain_dir", "conv_dir"])
def test_incomplete_persistent_pair_refused_before_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    slot = _setup_slot(tmp_path)
    _apply(monkeypatch, slot)
    env = dict(slot.env)
    cfg = contracts.load_docker_config(env)
    full = policy.evaluate_policy(cfg, slot.repo, _ARGV)
    assert isinstance(full, contracts.PolicyDecision)
    bad = dataclasses.replace(full, **{missing: None})
    assert isinstance(bad, contracts.PolicyDecision)
    present = "conv_dir" if missing == "brain_dir" else "brain_dir"
    assert getattr(bad, missing) is None
    assert getattr(bad, present) is not None
    with pytest.raises(ValueError):
        launch.build_docker_argv(
            cfg, bad, "agy-test", _ARGV, container_gemini_dir=tmp_path / "gem"
        )

    def forced(*args: Any, **kwargs: Any) -> Any:
        return bad

    monkeypatch.setattr(policy, "evaluate_policy", forced)
    monkeypatch.setattr(launch, "evaluate_policy", forced, raising=False)
    calls = _fake_docker(monkeypatch)
    assert launch.run_launcher(_ARGV, cwd=slot.repo, env=env) == 126
    assert not _runs(calls)


def _symlinked_conv(slot: Slot) -> None:
    other = slot.repo.parent / "elsewhere"
    other.mkdir()
    slot.conv.symlink_to(other)
    slot.brain.mkdir()


def _oauth_file(slot: Slot) -> None:
    slot.conv.mkdir()
    slot.brain.mkdir()
    (slot.conv / "oauth.txt").write_text("secret")


def _open_brain(slot: Slot) -> None:
    slot.conv.mkdir()
    slot.brain.mkdir()
    slot.brain.chmod(0o777)


_UNSAFE = {"symlink": _symlinked_conv, "oauth_file": _oauth_file, "brain_0777": _open_brain}


@pytest.mark.parametrize("variant", sorted(_UNSAFE))
def test_unsafe_conv_or_brain_dir_rejected_before_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    slot = _setup_slot(tmp_path)
    _UNSAFE[variant](slot)
    _apply(monkeypatch, slot)
    calls = _fake_docker(monkeypatch)
    assert launch.run_launcher(_ARGV, cwd=slot.repo, env=slot.env) == 126
    assert not _runs(calls)


def test_setup_lock_released_before_docker_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = _setup_slot(tmp_path)
    _apply(monkeypatch, slot)
    lock_path = slot.slot_home / ".gemini" / ".runtime-dirs.lock"
    acquired: list[bool] = []

    def probe() -> None:
        fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired.append(True)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            acquired.append(False)
        finally:
            os.close(fd)

    _fake_docker(monkeypatch, probe)
    assert launch.run_launcher(_ARGV, cwd=slot.repo, env=slot.env) == 0
    assert acquired == [True]


_TRANSIENT_SUFFIX = "-wal"


def _find_scan_runtime_dir() -> Callable[..., Any]:
    """Locate `scan_runtime_dir` in the agy_docker package (module-agnostic lookup)."""
    for module in (launch, policy, contracts):
        found = getattr(module, "scan_runtime_dir", None)
        if callable(found):
            return found
    package = importlib.import_module("docker_launcher.agy_docker")
    for info in pkgutil.iter_modules(package.__path__):
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        found = getattr(module, "scan_runtime_dir", None)
        if callable(found):
            return found
    raise AssertionError("scan_runtime_dir not found in docker_launcher.agy_docker")


class _VanishingEntry:
    """DirEntry proxy: transient `-wal` entry disappears between scandir() and stat()."""

    def __init__(self, entry: Any) -> None:
        self._entry = entry

    def __getattr__(self, item: str) -> Any:
        return getattr(self._entry, item)

    def _vanishing(self) -> bool:
        return str(self._entry.name).endswith(_TRANSIENT_SUFFIX)

    def stat(self, *args: Any, **kwargs: Any) -> Any:
        if self._vanishing():
            raise FileNotFoundError(self._entry.name)
        return self._entry.stat(*args, **kwargs)

    def is_file(self, *args: Any, **kwargs: Any) -> bool:
        if self._vanishing():
            raise FileNotFoundError(self._entry.name)
        return bool(self._entry.is_file(*args, **kwargs))

    def is_dir(self, *args: Any, **kwargs: Any) -> bool:
        if self._vanishing():
            raise FileNotFoundError(self._entry.name)
        return bool(self._entry.is_dir(*args, **kwargs))

    def is_symlink(self) -> bool:
        return bool(self._entry.is_symlink())


class _VanishingScandir:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __enter__(self) -> _VanishingScandir:
        return self

    def __exit__(self, *exc: object) -> None:
        self._inner.close()

    def __iter__(self) -> Any:
        for entry in self._inner:
            yield _VanishingEntry(entry)

    def close(self) -> None:
        self._inner.close()


def test_scan_runtime_dir_tolerates_vanishing_transient_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scan = _find_scan_runtime_dir()
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    good = tmp_path / "conv-good"
    good.mkdir()
    good.chmod(0o700)
    (good / "conv.db").write_bytes(b"db")
    (good / ("conv.db" + _TRANSIENT_SUFFIX)).write_bytes(b"wal")

    real_scandir: Any = os.scandir
    real_stat: Any = os.stat
    real_lstat: Any = os.lstat

    def vanishing_scandir(*args: Any, **kwargs: Any) -> Any:
        return _VanishingScandir(real_scandir(*args, **kwargs))

    def _gone(path: Any) -> bool:
        try:
            return os.fspath(path).endswith(_TRANSIENT_SUFFIX)
        except TypeError:
            return False

    def vanishing_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        if _gone(path):
            raise FileNotFoundError(os.fspath(path))
        return real_stat(path, *args, **kwargs)

    def vanishing_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        if _gone(path):
            raise FileNotFoundError(os.fspath(path))
        return real_lstat(path, *args, **kwargs)

    good_fd = os.open(good, dir_flags)
    try:
        with monkeypatch.context() as patched:
            patched.setattr(os, "scandir", vanishing_scandir)
            patched.setattr(os, "stat", vanishing_stat)
            patched.setattr(os, "lstat", vanishing_lstat)
            try:
                scan(good_fd, dir_flags)
            except ValueError as exc:  # pragma: no cover - regression guard
                raise AssertionError(
                    f"vanishing transient file must not be SLOT_UNSAFE: {exc}"
                ) from exc
    finally:
        os.close(good_fd)

    # Genuinely unsafe content is still refused (the tolerance is FileNotFoundError-only).
    linked = tmp_path / "conv-symlink"
    linked.mkdir()
    linked.chmod(0o700)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (linked / "conv.db").symlink_to(elsewhere)
    linked_fd = os.open(linked, dir_flags)
    try:
        with pytest.raises(ValueError, match="SLOT_UNSAFE"):
            scan(linked_fd, dir_flags)
    finally:
        os.close(linked_fd)

    oauth = tmp_path / "conv-oauth"
    oauth.mkdir()
    oauth.chmod(0o700)
    (oauth / "oauth.txt").write_text("secret")
    oauth_fd = os.open(oauth, dir_flags)
    try:
        with pytest.raises(ValueError, match="SLOT_UNSAFE"):
            scan(oauth_fd, dir_flags)
    finally:
        os.close(oauth_fd)
