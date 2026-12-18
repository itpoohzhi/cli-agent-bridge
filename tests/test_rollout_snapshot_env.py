# pyright: strict
"""W13: thin-template common-env snapshots, /health freeze, and fail-closed preflight."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from email.message import Message
import hashlib
import json
from pathlib import Path
import plistlib
import stat
from typing import NoReturn, cast
from urllib.request import Request

import pytest

from deploy import blue_green_rollout as bg
from deploy.rollout_checks import required_memory_mb
from deploy.rollout_driver import Rollout
from deploy.rollout_model import Generation

REPO = Path(__file__).resolve().parents[1]
HEALTH_KEYS = frozenset({"ok", "transport", "model", "active", "max_concurrent", "tool_emulation", "uptime_s"})
SECRET_KEYS = ("BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY", "AGY_BRIDGE_KEY", "FACTORY_API_KEY",
               "BRIDGE_API_KEY", "INTERNAL_SERVICE_KEY", "META_API_KEY", "API_KEY", "PRIVATE_TOKEN", "VAULT_SECRET")
SECRET_VALUES = tuple(f"secret-value-{key}" for key in SECRET_KEYS)
TOKEN_VALUES = {profile: f"secret-value-{key}" for profile, key in (("hub", "BRIDGE_KEY"), ("agy", "AGY_BRIDGE_KEY"))}
COMMON_KEYS = ("BRIDGE_OPERATION_LEDGER_PATH", "BRIDGE_DURABLE_RETRY_LEDGER", "BRIDGE_MAX_CONCURRENT",
               "BRIDGE_EXIT_TIMEOUT_S", "BRIDGE_MAX_HTTP_CONNECTIONS", "BRIDGE_INSTR_LIMIT")


def plist(path: Path) -> dict[str, object]:
    return cast(dict[str, object], plistlib.loads(path.read_bytes()))


def render_common(root: Path, profile: str) -> Path:
    path = root / "shared" / f"{profile}.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    timeout, memory_key, memory = ("300", "BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB", "1024") if profile == "hub" else (
        "180", "AGY_RESIDENT_MAX_RSS_MB", "512")
    entries = {"BRIDGE_OPERATION_LEDGER_PATH": str(root / "shared" / f"{profile}-operations.sqlite3"),
               "BRIDGE_DURABLE_RETRY_LEDGER": "false", "BRIDGE_MAX_CONCURRENT": "8",
               "BRIDGE_EXIT_TIMEOUT_S": timeout, memory_key: memory}
    _ = path.write_text("\n".join(f"{key}={json.dumps(value)}" for key, value in sorted(entries.items())) + "\n")
    path.chmod(0o600)
    return path


def render_pair(root: Path, profile: str) -> tuple[bg.Config, Path]:
    common = render_common(root, profile)
    service = bg.PROFILES[profile]
    agents = root / "LaunchAgents"
    agents.mkdir()
    template = (REPO / "deploy" / "launchd" / f"com.user.dsh-{profile}-generation.plist.in").read_text()
    paths: list[Path] = []
    for color, port in (("blue", 19882 if profile == "hub" else 19887), ("green", 19883 if profile == "hub" else 19888)):
        base, release = root / f"{profile}-{color}", root / f"{profile}-{color}" / "release"
        bridge_root, workspace = release / service.release_subpath, base / "workspace"
        entry = bridge_root / service.entrypoint_name
        entry.parent.mkdir(parents=True, exist_ok=True)
        _ = entry.write_text("#!/bin/bash\n")
        for directory in (workspace, base / "state", base / "clean-home"):
            directory.mkdir(parents=True, exist_ok=True)
        values = {"@COMMON_ENV_FILE@": common, "@DYNAMIC_CONFIG_PATH@": root / "dynamic" / f"{profile}-{color}.json",
                  "@BACKEND_PORT@": port, "@STATE_DIR@": base / "state", "@WORKSPACE_DIR@": workspace,
                  "@RELEASE_DIR@": release, "@RELEASE_BRIDGE_ROOT@": bridge_root,
                  "@CLEAN_HOME_DIR@": base / "clean-home", "@GENERATION@": color}
        text = template
        for token, value in values.items():
            text = text.replace(token, str(value))
        path = root / f"{profile}-{color}.plist"
        _ = path.write_text(text.replace("__HOME__", str(root / "home")))
        data = plist(path)
        env = cast(dict[str, str], data["EnvironmentVariables"])
        env.update({key: f"secret-value-{key}" for key in SECRET_KEYS if key not in env})
        _ = path.write_bytes(plistlib.dumps(data, sort_keys=False))
        if color == "blue":
            _ = (agents / f"{data['Label']}.plist").write_bytes(path.read_bytes())
        paths.append(path)
    blue, green = paths
    control = root / "port.txt"
    blue_port = 19882 if profile == "hub" else 19887
    _ = control.write_text(f"{blue_port}\n")
    proxy = agents / "proxy.plist"
    _ = proxy.write_bytes(plistlib.dumps({"Label": "proxy", "KeepAlive": True, "ProgramArguments": [
        "python3", "accept_proxy.py", "--listen-port", str(service.public_port), "--backend-port", str(blue_port),
        "--control-file", str(control)]}))
    return bg.Config(control, proxy, blue, green, agents, "gui/test", service.public_port, 0.05, 0.001, 4096,
                     profile=service, pre_drain_timeout_s=0.5), common


@pytest.fixture(params=("hub", "agy"))
def layout(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[bg.Config, Path, str]:
    profile = cast(str, request.param)
    config, common = render_pair(tmp_path.resolve(), profile)
    return config, common, profile


@dataclass
class FakeOpener:
    config: bg.Config
    old: Generation
    candidate: Generation
    secret: str
    routed_port: int = field(init=False)
    health_bodies: list[dict[str, object]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.routed_port = self.old.port

    def health(self) -> dict[str, object]:
        body: dict[str, object] = {"ok": True, "transport": "universal-bridge", "model": "fake", "active": 0,
                                  "max_concurrent": 8, "tool_emulation": True, "uptime_s": 1}
        self.health_bodies.append(body)
        return body

    def response(self, body: dict[str, object], sha: str, boot: str) -> FakeResponse:
        return FakeResponse(body, sha, boot)

    def __call__(self, request: Request, timeout: float) -> FakeResponse:
        assert timeout > 0 and request.host.startswith("127.0.0.1:")
        port, path = int(request.host.rsplit(":", 1)[1]), request.selector
        target = self.routed_port if port == self.config.public_port else port
        if path == self.config.profile.pre_drain_path:
            assert target == self.old.port and self.config.profile.name == "agy"
            assert request.get_header("Authorization") == f"Bearer {self.secret}"
            done = request.data is None
            return self.response(
                {"ok": True, "draining": True, "state": "stopped" if done else "draining", "active": 0,
                 "active_http_turns": 0, "active_procs": 0, "drain_completed": done},
                "a" * 40, "1.0",
            )
        if path == "/health":
            if target == self.old.port:
                return self.response(self.health(), "a" * 40, "1.0")
            return self.response(self.health(), "b" * 40, "2.0")
        assert path == "/v1/models" and target == self.candidate.port
        assert request.get_header("Authorization") == f"Bearer {self.secret}"
        return self.response({"data": []}, "b" * 40, "2.0")


class FakeResponse:
    status: int = 200
    headers: Message
    body: bytes

    def __init__(self, body: dict[str, object], sha: str, boot: str) -> None:
        self.headers = Message()
        self.headers["X-Bridge-Git-Head-Sha"], self.headers["X-Bridge-Boot-Ts"] = sha, boot
        self.body = json.dumps(body).encode()

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def read(self, size: int) -> bytes:
        return self.body[:size]


def fake_runner(*, vm_pages: int = 200000) -> bg.Runner:
    def run(argv: Sequence[str], timeout: float) -> str:
        assert timeout > 0
        if argv[0] == "vm_stat":
            return (f"Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: {vm_pages}.\n"
                    "Pages inactive: 1.\nPages speculative: 1.\n")
        if argv[0] == "git":
            return (str(Path(argv[2]).resolve()) if "--show-toplevel" in argv else "b" * 40) + "\n"
        action = argv[1]
        if action == "print":
            label = cast(str, argv[2]).rsplit("/", 1)[-1]
            timeout_s = 180 if "agy" in label else 300
            return f"\tpid = 42\n\texit timeout = {timeout_s}\n"
        return ""
    return run


def kill_reload(pid: int, sig: int, config: bg.Config, opener: FakeOpener) -> None:
    assert pid > 1 and sig == 1  # signal.SIGHUP, without importing signal solely for the fake.
    opener.routed_port = int(config.control_file.read_text())


def no_http(_request: Request, _timeout: float) -> NoReturn:
    pytest.fail("HTTP before Phase A")


def files(config: bg.Config) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in config.control_file.parent.rglob("*")
            if path.is_file() and path.name != "rollout.lock"}


@pytest.mark.parametrize("profile", ("hub", "agy"))
def test_generation_merges_shared_common_env(tmp_path: Path, profile: str) -> None:
    config, common = render_pair(tmp_path.resolve(), profile)
    assert stat.S_IMODE(common.stat().st_mode) == 0o600
    for path, port, timeout in ((config.blue_plist, 19882 if profile == "hub" else 19887,
                                 300 if profile == "hub" else 180),
                                (config.green_plist, 19883 if profile == "hub" else 19888,
                                 300 if profile == "hub" else 180)):
        item = bg.generation(path, bg.PROFILES[profile])
        env = dict(item.env)
        assert item.exit_timeout == timeout and item.port == port
        assert env["BRIDGE_MAX_CONCURRENT"] == "8" and env["BRIDGE_EXIT_TIMEOUT_S"] == str(timeout)
        assert required_memory_mb(env, None) > 0
        assert item.effective is not None and item.effective.managed
        assert item.effective.common_env_sha256 == hashlib.sha256(common.read_bytes()).hexdigest()
        for key, value in zip(SECRET_KEYS, SECRET_VALUES, strict=True):
            assert env[key] == value
            assert key not in item.effective.non_secret_snapshot()
            assert value not in json.dumps(item.effective.non_secret_snapshot())


@pytest.mark.parametrize("profile", ("hub", "agy"))
def test_switch_captures_exact_non_secret_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str) -> None:
    config, common = render_pair(tmp_path.resolve(), profile)
    active, candidate = bg.active_generation(config)
    opener = FakeOpener(config, active, candidate, TOKEN_VALUES[profile])
    runner = fake_runner()
    monkeypatch.setattr(bg.os, "kill", lambda pid, sig: kill_reload(pid, sig, config, opener))
    monkeypatch.setenv("BRIDGE_KEY" if profile == "hub" else "AGY_BRIDGE_KEY", TOKEN_VALUES[profile])
    instance = Rollout(config, runner, cast(bg.Opener, opener))
    instance.switch(active, candidate)
    snapshot = instance.last_env_snapshot
    assert snapshot is not None
    assert set(snapshot) == {"active", "candidate", "common_env_sha256", "common_env_sha256_match",
                             "active_non_secret_snapshot_sha256", "candidate_non_secret_snapshot_sha256"}
    for key in (*COMMON_KEYS, *SECRET_KEYS):
        assert key not in snapshot
    assert SECRET_VALUES and all(value not in json.dumps(snapshot) for value in SECRET_VALUES)
    assert snapshot["common_env_sha256"] == hashlib.sha256(common.read_bytes()).hexdigest()
    assert snapshot["common_env_sha256_match"] is True
    for name, item in (("active", active), ("candidate", candidate)):
        assert item.effective is not None
        side = cast(dict[str, object], snapshot[name])
        assert set(side) == {"label", "port", "managed", "common_env_path", "common_env_sha256",
                             "non_secret_snapshot_sha256"}
        assert side["common_env_sha256"] == item.effective.common_env_sha256
        assert side["non_secret_snapshot_sha256"] == item.effective.non_secret_snapshot_sha256
        assert snapshot[f"{name}_non_secret_snapshot_sha256"] == item.effective.non_secret_snapshot_sha256
    assert all(set(body) == HEALTH_KEYS for body in opener.health_bodies)
    assert config.control_file.read_text().strip() == str(candidate.port)


def edit_green(config: bg.Config, key: str, value: str) -> None:
    data = plist(config.green_plist)
    env = cast(dict[str, str], data["EnvironmentVariables"])
    env[key] = value
    _ = config.green_plist.write_bytes(plistlib.dumps(data, sort_keys=False))


@pytest.mark.parametrize("failure", ("mode", "symlink", "ledger-override"))
def test_unsafe_common_env_stops_before_phase_a(
    layout: tuple[bg.Config, Path, str], monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    config, common, profile = layout
    if failure == "mode":
        common.chmod(0o644)
    elif failure == "symlink":
        target = common.with_name("real.env")
        common.rename(target)
        _ = common.symlink_to(target.name)
    else:
        edit_green(config, "BRIDGE_OPERATION_LEDGER_PATH", str(common.parent / "rogue.sqlite3"))
    before = files(config)
    runner = fake_runner()
    calls: list[tuple[object, ...]] = []

    def checked(argv: Sequence[str], timeout: float) -> str:
        calls.append(tuple(argv))
        return runner(argv, timeout)

    monkeypatch.setenv("BRIDGE_KEY" if profile == "hub" else "AGY_BRIDGE_KEY", TOKEN_VALUES[profile])
    with pytest.raises(bg.RolloutError):
        bg.rollout(config, checked, cast(bg.Opener, no_http))
    assert calls == []
    assert files(config) == before
