# pyright: strict
"""W13: deterministic fake-launchd A/B/C rollout, including KeepAlive and drain ordering."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from email.message import Message
import json
from pathlib import Path
import plistlib
import signal
from typing import cast
from urllib.request import Request

import pytest

from deploy import blue_green_rollout as bg

REPO = Path(__file__).resolve().parents[1]
OLD_SHA, NEW_SHA = "a" * 40, "b" * 40
VM_OK = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 200000.\nPages inactive: 1.\nPages speculative: 1.\n"
Event = tuple[object, ...]


class Response:
    status: int = 200
    headers: Message
    body: bytes

    def __init__(self, body: dict[str, object], sha: str, boot: str = "1.0", *, ok: bool = True) -> None:
        self.headers = Message()
        self.headers["X-Bridge-Git-Head-Sha"], self.headers["X-Bridge-Boot-Ts"] = sha, boot
        self.body = json.dumps(body | {"ok": ok}).encode()

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def read(self, size: int) -> bytes:
        return self.body[:size]


def health_body() -> dict[str, object]:
    return {"transport": "universal-bridge", "model": "fake", "active": 0,
            "max_concurrent": 4, "tool_emulation": True, "uptime_s": 1}


def drain_body(done: bool, active: int) -> dict[str, object]:
    return {"ok": True, "draining": True, "state": "stopped" if done else "draining", "active": active,
            "active_http_turns": active, "active_procs": active, "drain_completed": done}


def plist(path: Path) -> dict[str, object]:
    return cast(dict[str, object], plistlib.loads(path.read_bytes()))


def keepalive(path: Path) -> bool:
    assert plist(path)["KeepAlive"] is True
    return True


@dataclass
class Host:
    config: bg.Config
    profile: str
    active: bg.Generation
    candidate: bg.Generation
    events: list[Event] = field(default_factory=list)
    loaded: set[str] = field(init=False)
    keepalive: dict[str, bool] = field(init=False)
    routed_port: int = field(init=False)
    ready: bool = True
    reject_hup: bool = False
    fail_bootout: str = ""
    drain_polls: int = 0
    drain_completed: bool = False
    drain_active: int = 0

    def __post_init__(self) -> None:
        self.loaded = {self.active.label}
        self.keepalive = {self.active.label: keepalive(self.config.launch_agents / f"{self.active.label}.plist")}
        self.routed_port = self.active.port

    def run(self, argv: Sequence[str], timeout: float) -> str:
        assert timeout > 0
        self.events.append(tuple(argv))
        if argv[0] == "vm_stat":
            return VM_OK
        if argv[0] == "git":
            return (str(Path(argv[2]).resolve()) if "--show-toplevel" in argv else NEW_SHA) + "\n"
        assert argv[0] == "launchctl"
        action, label = argv[1], argv[2].rsplit("/", 1)[-1]
        if action == "print":
            if label == "proxy":
                return "\tpid = 42\n\texit timeout = 300\n"
            if label not in self.loaded:
                if self.keepalive.get(label, False):
                    self.events.append(("respawn", label))
                    self.loaded.add(label)
                else:
                    raise bg.RolloutError("job is not loaded")
            return f"\tpid = 42\n\texit timeout = {self.active.exit_timeout}\n"
        if action == "bootstrap":
            data = plist(Path(argv[3]))
            loaded_label = cast(str, data["Label"])
            assert loaded_label not in self.loaded and data["KeepAlive"] is True
            self.keepalive[loaded_label] = True
            self.loaded.add(loaded_label)
            self.events.append(("start", loaded_label))
            return ""
        assert action == "bootout"
        installed = self.config.launch_agents / f"{label}.plist"
        _ = keepalive(installed if installed.exists() else self.config.green_plist)
        if self.profile == "agy" and label == self.active.label:
            assert self.drain_completed and self.drain_active == 0
        if label == self.fail_bootout:
            self.events.append(("bootout-error", label))
            raise bg.RolloutError("bootout failed")
        self.loaded.remove(label)
        self.keepalive[label] = False
        self.events.append(("stop", label))
        return ""

    def open(self, request: Request, timeout: float) -> Response:
        assert timeout >= 0 and request.host.startswith("127.0.0.1:")
        port, path = int(request.host.rsplit(":", 1)[1]), request.selector
        self.events.append((request.get_method(), port, path))
        if path == "/v1/drain":
            assert self.profile == "agy"
            assert request.get_header("Authorization") == f"Bearer {self.profile}-secret-value"
            if request.get_method() == "POST":
                self.drain_active = 1
                return Response(drain_body(False, 1), OLD_SHA)
            self.drain_polls += 1
            self.drain_completed = self.drain_polls >= 2
            self.drain_active = 0 if self.drain_completed else 1
            return Response(drain_body(self.drain_completed, self.drain_active), OLD_SHA)
        target = self.routed_port if port == self.config.public_port else port
        if path == "/v1/models":
            assert target == self.candidate.port
            assert request.get_header("Authorization") == f"Bearer {self.profile}-secret-value"
            return Response({"data": []}, NEW_SHA, "2.0")
        assert path == "/health" and target in (self.active.port, self.candidate.port)
        old = target == self.active.port
        return Response(health_body(), OLD_SHA if old else NEW_SHA, "1.0" if old else "2.0", ok=old or self.ready)

    def kill(self, pid: int, sig: int) -> None:
        port = int(self.config.control_file.read_text())
        self.events.append(("HUP", pid, sig, port))
        if not self.reject_hup or port == self.active.port:
            self.routed_port = port

    def rollout(self) -> None:
        bg.rollout(self.config, self.run, cast(bg.Opener, self.open))


def write_common(path: Path, profile: str) -> None:
    entries = {"BRIDGE_OPERATION_LEDGER_PATH": str(path.parent / f"{profile}-operations.sqlite3"),
               "BRIDGE_DURABLE_RETRY_LEDGER": "false", "BRIDGE_MAX_CONCURRENT": "4",
               "BRIDGE_EXIT_TIMEOUT_S": "300" if profile == "hub" else "180"}
    entries["BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB" if profile == "hub" else "AGY_RESIDENT_MAX_RSS_MB"] = (
        "1024" if profile == "hub" else "512"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("\n".join(f"{key}={json.dumps(value)}" for key, value in sorted(entries.items())) + "\n")
    path.chmod(0o600)


def render_config(root: Path, profile: str) -> bg.Config:
    service = bg.PROFILES[profile]
    common, agents = root / "shared" / f"{profile}.env", root / "LaunchAgents"
    write_common(common, profile)
    agents.mkdir()
    template = (REPO / "deploy" / "launchd" / f"com.user.dsh-{profile}-generation.plist.in").read_text()
    paths: list[Path] = []
    for color, port in (("blue", 19882 if profile == "hub" else 19887), ("green", 19883 if profile == "hub" else 19888)):
        base, release = root / f"{profile}-{color}", root / f"{profile}-{color}" / "release"
        bridge_root = release / service.release_subpath
        entry, workspace = bridge_root / service.entrypoint_name, base / "workspace"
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
        env["BRIDGE_KEY" if profile == "hub" else "AGY_BRIDGE_KEY"] = f"{profile}-secret-value"
        _ = path.write_bytes(plistlib.dumps(data, sort_keys=False))
        if color == "blue":
            _ = (agents / f"{cast(str, data['Label'])}.plist").write_bytes(path.read_bytes())
        paths.append(path)
    blue, green = paths
    public, control = service.public_port, root / "port.txt"
    _ = control.write_text(f"{19882 if profile == 'hub' else 19887}\n")
    proxy = agents / "proxy.plist"
    _ = proxy.write_bytes(plistlib.dumps({"Label": "proxy", "KeepAlive": True, "ProgramArguments": [
        "python3", "accept_proxy.py", "--listen-port", str(public), "--backend-port", control.read_text().strip(),
        "--control-file", str(control)]}))
    return bg.Config(control, proxy, blue, green, agents, "gui/test", public, 0.05, 0.001, 4096,
                     profile=service, pre_drain_timeout_s=0.5)


@pytest.fixture(params=("hub", "agy"))
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Host:
    profile = cast(str, request.param)
    config = render_config(tmp_path.resolve(), profile)
    active, candidate = bg.active_generation(config)
    instance = Host(config, profile, active, candidate)
    monkeypatch.setattr(bg.os, "kill", instance.kill)
    monkeypatch.setenv("BRIDGE_KEY" if profile == "hub" else "AGY_BRIDGE_KEY", f"{profile}-secret-value")
    return instance


def bootouts(host: Host) -> list[Event]:
    return [event for event in host.events if event[:2] == ("launchctl", "bootout")]


def lifecycle(host: Host) -> list[Event]:
    return [event for event in host.events if event[0] in ("start", "stop", "respawn")]


def rollout_files(config: bg.Config) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in config.control_file.parent.rglob("*")
            if path.is_file() and path.name != "rollout.lock"}


def test_full_abc_success_keepalive_and_no_silent_respawn(host: Host) -> None:
    active, candidate = bg.active_generation(host.config)
    for path in (host.config.blue_plist, host.config.green_plist):
        assert keepalive(path)
    host.rollout()
    assert host.config.control_file.read_text().strip() == str(candidate.port)
    assert bg.active_generation(host.config)[0].port == candidate.port
    assert host.loaded == {candidate.label}
    assert lifecycle(host) == [("start", candidate.label), ("stop", active.label)]
    assert bootouts(host) == [("launchctl", "bootout", f"gui/test/{active.label}")]
    if host.profile == "agy":
        drains = [event for event in host.events if event[1:] == (active.port, "/v1/drain")]
        assert [event[0] for event in drains] == ["POST", "GET", "GET"]
        assert host.drain_completed and host.drain_active == 0
        assert host.events.index(drains[-1]) < host.events.index(bootouts(host)[0])
    else:
        assert not any(len(event) == 3 and event[2] == "/v1/drain" for event in host.events)


def test_phase_a_failure_unloads_candidate_and_preserves_active(host: Host) -> None:
    active, candidate = bg.active_generation(host.config)
    before, host.ready = rollout_files(host.config), False
    with pytest.raises(bg.RolloutError, match="readiness timeout"):
        host.rollout()
    assert rollout_files(host.config) == before
    assert host.loaded == {active.label}
    assert not any(event[0] == "HUP" for event in host.events)
    assert bootouts(host) == [("launchctl", "bootout", f"gui/test/{candidate.label}")]
    assert lifecycle(host) == [("start", candidate.label), ("stop", candidate.label)]


def test_phase_b_failure_restores_files_sighup_and_identity(host: Host) -> None:
    active, candidate = bg.active_generation(host.config)
    before, host.reject_hup = rollout_files(host.config), True
    with pytest.raises(bg.RolloutError, match="proxy route identity mismatch"):
        host.rollout()
    assert rollout_files(host.config) == before
    assert host.loaded == {active.label}
    hups = [event for event in host.events if event[0] == "HUP"]
    assert hups == [("HUP", 42, signal.SIGHUP, candidate.port), ("HUP", 42, signal.SIGHUP, active.port)]
    assert host.events[-4:] == [("HUP", 42, signal.SIGHUP, active.port),
                                ("GET", host.config.public_port, "/health"),
                                ("launchctl", "bootout", f"gui/test/{candidate.label}"),
                                ("stop", candidate.label)]
    assert lifecycle(host) == [("start", candidate.label), ("stop", candidate.label)]


def test_phase_c_bootout_error_requires_manual_recovery(host: Host) -> None:
    active, candidate = bg.active_generation(host.config)
    host.fail_bootout = active.label
    with pytest.raises(bg.RolloutError) as error:
        host.rollout()
    # Current driver wraps the sentinel but still starts zero recovery commands.
    assert str(error.value).removeprefix("rollback failed: ") == (
        "phase C: old bootout started; recovery required"
    )
    assert host.config.control_file.read_text().strip() == str(candidate.port)
    assert bootouts(host) == [("launchctl", "bootout", f"gui/test/{active.label}")]
    assert [event for event in host.events if event[0] == "HUP"] == [("HUP", 42, signal.SIGHUP, candidate.port)]
    assert host.loaded == {active.label, candidate.label}
    assert lifecycle(host) == [("start", candidate.label)]
    assert host.events[-1] == ("bootout-error", active.label)
