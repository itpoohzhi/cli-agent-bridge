"""Rollout phase boundaries with real temporary files and fake host services."""
from collections.abc import Sequence
from dataclasses import replace
from email.message import Message
import fcntl
import json
from pathlib import Path
import plistlib
import signal
from urllib.request import Request

import pytest

from deploy import blue_green_rollout as bg

class Response:
    def __init__(self, status: int, sha: str, ok: bool = True, boot: str = "1.0") -> None:
        self.status = status
        self.headers = Message()
        self.headers["X-Bridge-Git-Head-Sha"] = sha
        self.headers["X-Bridge-Boot-Ts"] = boot
        self.body = json.dumps({"ok": ok, "data": [{"id": "test"}]}).encode()
    def __enter__(self):
        return self
    def __exit__(self, *_):
        return False
    def read(self, size: int) -> bytes:
        return self.body[:size]

class Host:
    def __init__(self, config: bg.Config) -> None:
        self.config = config
        self.routed_port = 19882
        self.events = []
        self.ready = True
        self.sha = "b" * 40
        self.models_status = 200
        self.print_timeout = 300
        self.reject_hup = False
        self.fail_bootout = ""
        self.loaded_labels: set[str] = {"generation-blue"}
        self.plist_at_bootout: bytes | None = None
    def run(self, argv: Sequence[str], timeout: float) -> str:
        assert timeout > 0
        self.events.append(tuple(argv))
        if argv[0] == "git":
            return "b" * 40 + "\n"
        if argv[1] == "print":
            return f"\tpid = 42\n\texit timeout = {self.print_timeout}\n"
        if argv[1] == "bootstrap":
            label = plistlib.loads(Path(argv[3]).read_bytes())["Label"]
            if label in self.loaded_labels:
                raise bg.RolloutError(f"{label} already loaded")
            self.loaded_labels.add(label)
        if argv[1] == "bootout":
            label = argv[2].rsplit("/", 1)[-1]
            self.plist_at_bootout = bg.Snapshot.read(self.config.launch_agents / f"{label}.plist").data
            if label == self.fail_bootout:
                raise bg.RolloutError("bootout failed")
            self.loaded_labels.remove(label)
        return ""

    def open(self, request: Request, timeout: float) -> Response:
        assert request.get_header("Connection") == "close"
        port = int(request.host.split(":")[1])
        self.events.append((request.get_method(), port, request.selector))
        if request.selector in ("/v1/models", "/v1/chat/completions"):
            assert request.get_header("Authorization") == "Bearer test-secret"
            return Response(self.models_status, self.sha)
        target = self.routed_port if port == self.config.public_port else port
        if target == 19882:
            return Response(200, "a" * 40)
        return Response(200, self.sha, self.ready, boot="2.0")

    def kill(self, pid: int, sig: int) -> None:
        port = int(self.config.control_file.read_text())
        self.events.append(("HUP", pid, sig, port))
        if not self.reject_hup or port == 19882:
            self.routed_port = port

    def rollout(self, **overrides) -> None:
        bg.rollout(replace(self.config, **overrides), self.run, self.open)

def write_generation(path: Path, label: str, port: int) -> None:
    release = path.parent / label
    path.write_bytes(plistlib.dumps({
        "Label": label,
        "ExitTimeOut": 300,
        "ProgramArguments": ["/bin/bash", str(release / "start.sh")],
        "WorkingDirectory": str(release / "workspace"),
        "EnvironmentVariables": {"BRIDGE_PORT": str(port), "BRIDGE_STATE_DIR": str(release / "state")},
        "KeepAlive": True,
    }))

@pytest.fixture
def host(tmp_path, monkeypatch):
    launch_agents = tmp_path / "LaunchAgents"
    launch_agents.mkdir()
    proxy = launch_agents / "proxy.plist"
    blue, green = tmp_path / "blue.plist", tmp_path / "green.plist"
    control = tmp_path / "port.txt"
    control.write_bytes(b"19882\n")
    proxy.write_bytes(plistlib.dumps({
        "Label": "proxy",
        "ProgramArguments": ["python3", "accept_proxy.py", "--listen-port", "9882",
                             "--backend-port", "19882", "--control-file", str(control)],
        "KeepAlive": True,
    }))
    write_generation(blue, "generation-blue", 19882)
    write_generation(green, "generation-green", 19883)
    (launch_agents / "generation-blue.plist").write_bytes(blue.read_bytes())
    config = bg.Config(control, proxy, blue, green, launch_agents, "gui/123", 9882, 0.02, 0.001, 4096)
    instance = Host(config)
    monkeypatch.setattr(bg.os, "kill", instance.kill)
    monkeypatch.setenv("BRIDGE_KEY", "test-secret")
    return instance

def files(config: bg.Config) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in config.control_file.parent.rglob("*")
            if path.is_file() and path.name != "rollout.lock"}

@pytest.mark.parametrize("print_timeout", [300, 60])
def test_inverts_active_generation(host, capsys, print_timeout):
    config = host.config
    host.print_timeout = print_timeout
    assert [item.port for item in bg.active_generation(config)] == [19882, 19883]
    host.rollout()
    assert [item.port for item in bg.active_generation(config)] == [19883, 19882]
    warning = "WARNING: effective launchd exit timeout 60s < plist ExitTimeOut 300s\n"
    assert capsys.readouterr().out == (warning if print_timeout == 60 else "")

def test_generation_rejects_mismatched_env_exit_timeout(host):
    green = host.config.green_plist
    rendered = plistlib.loads(green.read_bytes())
    rendered["EnvironmentVariables"]["BRIDGE_EXIT_TIMEOUT_S"] = "60"
    green.write_bytes(plistlib.dumps(rendered))
    with pytest.raises(bg.RolloutError, match="BRIDGE_EXIT_TIMEOUT_S must match ExitTimeOut"):
        bg.generation(green)

def test_mismatch_stops_before_mutations(host):
    config = host.config
    config.control_file.write_bytes(b"19883\n")
    before = files(config)
    with pytest.raises(bg.RolloutError, match="STOP: port.txt"):
        host.rollout()
    assert files(config) == before
    assert not list(config.control_file.parent.glob("rollout.lock"))
    assert not host.events

@pytest.mark.parametrize(("field", "value", "message"), [
    ("ready", False, "ok is not true"),
    ("sha", "c" * 40, "SHA mismatch"),
    ("models_status", 401, "HTTP 401"),
    ("print_timeout", 301, "ExitTimeOut mismatch"),
    ("print_timeout", 0, "ExitTimeOut mismatch"),
])
def test_phase_a_preserves_route_and_unloads_candidate(host, field, value, message):
    setattr(host, field, value)
    before = files(host.config)
    inode = host.config.control_file.stat().st_ino
    with pytest.raises(bg.RolloutError, match=message) as error:
        host.rollout()
    assert "test-secret" not in str(error.value)
    assert files(host.config) == before
    assert host.config.control_file.stat().st_ino == inode
    assert not any(event[0] == "HUP" for event in host.events)
    assert host.events[-1] == ("launchctl", "bootout", "gui/123/generation-green")

def test_publish_is_atomic_and_bootout_follows_validation(host, monkeypatch):
    config = host.config
    actual_replace = bg.os.replace
    def record_replace(source, destination):
        if destination == config.control_file:
            assert source.parent == destination.parent and source != destination
            assert source.read_bytes() == b"19883\n"
            assert destination.read_bytes() == b"19882\n"
            host.events.append(("replace-control",))
        actual_replace(source, destination)
    monkeypatch.setattr(bg.os, "replace", record_replace)
    host.rollout(chat_probe_model="test")
    readiness = host.events.index(("GET", 19883, "/v1/models"))
    assert host.events[readiness:readiness + 2] == [
        ("GET", 19883, "/v1/models"), ("POST", 19883, "/v1/chat/completions"),
    ]
    assert host.events[-4:] == [
        ("replace-control",),
        ("HUP", 42, signal.SIGHUP, 19883),
        ("GET", 9882, "/health"),
        ("launchctl", "bootout", "gui/123/generation-blue"),
    ]
    assert config.control_file.read_bytes() == b"19883\n"

def test_align_preserves_other_proxy_keys_and_installs_rendered_candidate(host):
    config = host.config
    expected = plistlib.loads(config.proxy_plist.read_bytes())
    index = expected["ProgramArguments"].index("--backend-port") + 1
    expected["ProgramArguments"][index] = "19883"
    host.rollout(proxy_pid=77)
    assert ("HUP", 77, signal.SIGHUP, 19883) in host.events
    assert not any(event[:3] == ("launchctl", "print", "gui/123/proxy") for event in host.events)
    assert plistlib.loads(config.proxy_plist.read_bytes()) == expected
    assert (config.launch_agents / "generation-green.plist").read_bytes() == config.green_plist.read_bytes()
    assert not (config.launch_agents / "generation-blue.plist").exists()

@pytest.mark.parametrize(("existing", "fail_bootout"), [(False, False), (True, False), (False, True)])
def test_phase_b_restores_snapshots_and_allows_retry(host, existing, fail_bootout):
    config = host.config
    target = config.launch_agents / "generation-green.plist"
    rendered = config.green_plist.read_bytes()
    if existing:
        target.write_bytes(plistlib.dumps({"Label": "generation-green", "stored": "original"}))
    host.reject_hup = True
    before = files(config)
    host.fail_bootout = "generation-green" if fail_bootout else ""
    message = "rollback failed: bootout failed" if fail_bootout else "proxy route identity mismatch"
    with pytest.raises(bg.RolloutError, match=message):
        host.rollout()
    assert [event for event in host.events if event[0] == "HUP"] == [
        ("HUP", 42, signal.SIGHUP, 19883), ("HUP", 42, signal.SIGHUP, 19882),
    ]
    assert host.events[-2:] == [("GET", 9882, "/health"), ("launchctl", "bootout", "gui/123/generation-green")]
    assert host.plist_at_bootout == rendered
    if fail_bootout:
        before[target] = rendered
        assert files(config) == before
        assert host.loaded_labels == {"generation-blue", "generation-green"}
        return
    assert files(config) == before
    assert host.loaded_labels == {"generation-blue"}
    host.reject_hup = False
    host.rollout()
    assert host.loaded_labels == {"generation-green"}
    assert host.routed_port == 19883

def test_phase_c_never_restores_old_port(host):
    config = host.config
    host.fail_bootout = "generation-blue"
    with pytest.raises(bg.RolloutError, match="phase C: old bootout started"):
        host.rollout()
    assert config.control_file.read_bytes() == b"19883\n"
    assert [event for event in host.events if event[0] == "HUP"] == [("HUP", 42, signal.SIGHUP, 19883)]
    assert bg.active_generation(config)[0].port == 19883

def test_flock_refuses_parallel_rollout(host):
    lock = host.config.control_file.with_name("rollout.lock")
    before = files(host.config)
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(bg.RolloutError, match="rollout.lock is held"):
            host.rollout()
    assert not host.events
    assert files(host.config) == before

def test_dry_run_cli_accepts_env_and_prints_drift_plan(host, monkeypatch, capsys):
    config = host.config
    config.control_file.write_bytes(b"19883\n")
    for option in ("control_file", "proxy_plist", "blue_plist", "green_plist", "launch_agents"):
        monkeypatch.setenv(f"BRIDGE_ROLLOUT_{option.upper()}", str(getattr(config, option)))
    before = files(config)
    assert bg.main(["--dry-run"]) == 0
    assert "STOP: port.txt" in capsys.readouterr().out
    assert not config.control_file.with_name("rollout.lock").exists()
    assert not host.events
    assert files(config) == before

def test_shared_workspace_warns_and_continues(host, capsys):
    green = host.config.green_plist
    rendered = plistlib.loads(green.read_bytes())
    rendered["WorkingDirectory"] = plistlib.loads(host.config.blue_plist.read_bytes())["WorkingDirectory"]
    green.write_bytes(plistlib.dumps(rendered))
    host.rollout()
    assert "WARNING: shared workspace" in capsys.readouterr().out
    assert host.routed_port == 19883

def test_align_write_failure_after_hup_rolls_back(host, monkeypatch):
    config = host.config
    original = bg.replace
    before = files(config)
    def fail_install(path, data):
        if path == config.launch_agents / "generation-green.plist":
            raise OSError("injected write failure")
        original(path, data)
    monkeypatch.setattr(bg, "replace", fail_install)
    with pytest.raises(bg.RolloutError):
        host.rollout()
    assert files(config) == before
    assert [event[-1] for event in host.events if event[0] == "HUP"] == [19883, 19882]

def test_progress_renews_readiness_window(host, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(bg.time, "monotonic", lambda: now[0])
    def slow_probe(request, limit):
        if request.host.endswith(":19883"):
            elapsed = host.config.ready_timeout_s * 0.75
            assert elapsed < limit
            now[0] += elapsed
        return host.open(request, limit)
    bg.rollout(host.config, host.run, slow_probe)
    assert now[0] > host.config.ready_timeout_s
    assert host.routed_port == 19883
