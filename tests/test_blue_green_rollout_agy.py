"""Профиль `agy` blue/green rollout: строгие проверки до Phase A и аутентифицированный pre-drain в Phase C."""
from collections.abc import Sequence
from collections.abc import Callable
from dataclasses import replace
from email.message import Message
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from urllib.request import Request

import pytest

from deploy import blue_green_rollout as bg
from deploy.rollout_checks import pre_drain
from deploy.rollout_model import AGY_PROFILE, HUB_PROFILE, PROFILES, NotReady

REPO = Path(__file__).resolve().parents[1]

SHA = "b" * 40
VM_OK = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:  200000.\nPages inactive:  1.\nPages speculative:  1.\n"
VM_LOW = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:  1000.\nPages inactive:  1.\nPages speculative:  1.\n"


class Response:
    def __init__(self, status: int, sha: str, body: dict, boot: str = "1.0") -> None:
        self.status, self.headers = status, Message()
        self.headers["X-Bridge-Git-Head-Sha"], self.headers["X-Bridge-Boot-Ts"] = sha, boot
        self.body = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, size: int) -> bytes:
        return self.body[:size]


def drain_body(done: bool, n_active: int, /, **over: object) -> dict:
    """Полный контракт `/v1/drain` (как у `DrainStatusDTO`)."""
    body = {"ok": True, "draining": True, "state": "stopped" if done else "draining", "active": n_active,
            "active_http_turns": 0, "active_procs": n_active, "drain_completed": done}
    return body | over


class Host:
    def __init__(self, config: bg.Config, root: Path) -> None:
        self.config, self.root = config, root
        self.routed_port, self.events = 19887, []
        self.vm_stat, self.toplevel_override = VM_OK, ""
        self.drain_post_status, self.polls_until_done, self.polls = 200, 2, 0
        self.get_calls, self.fail_get_calls, self.get_always_fail = 0, set[int](), False
        self.get_body: Callable[[bool], dict] | None = None
        self.loaded = {"agy-blue"}

    def run(self, argv: Sequence[str], timeout: float) -> str:
        self.events.append(tuple(argv))
        if argv[0] == "vm_stat":
            return self.vm_stat
        if argv[0] == "git":
            return (self.toplevel_override or argv[2]) + "\n" if "--show-toplevel" in argv else SHA + "\n"
        if argv[1] == "print":
            return "\tpid = 42\n\texit timeout = 180\n"
        if argv[1] == "bootstrap":
            self.loaded.add(plistlib.loads(Path(argv[3]).read_bytes())["Label"])
        return ""

    def open(self, request: Request, timeout: float) -> Response:
        port, path = int(request.host.split(":")[1]), request.selector
        self.events.append((request.get_method(), port, path, request.get_header("Authorization")))
        if path == "/v1/drain":
            if request.get_method() == "POST":
                return Response(self.drain_post_status, SHA, drain_body(False, 1, started=True))
            self.get_calls += 1
            if self.get_always_fail or self.get_calls in self.fail_get_calls:
                raise OSError("listener down")
            self.polls += 1
            done = self.polls >= self.polls_until_done
            return Response(200, SHA, (self.get_body or (lambda d: drain_body(d, 0 if d else 1)))(done))
        if path == "/v1/models":
            return Response(200, SHA, {"data": []})
        target = self.routed_port if port == self.config.public_port else port
        return Response(200, "a" * 40 if target == 19887 else SHA, {"ok": True}, boot="1.0" if target == 19887 else "2.0")

    def kill(self, pid: int, sig: int) -> None:
        self.routed_port = int(self.config.control_file.read_text())

    def rollout(self, **overrides) -> None:
        bg.rollout(replace(self.config, **overrides), self.run, self.open)

    def drain_events(self) -> list:
        return [e for e in self.events if len(e) == 4 and e[2] == "/v1/drain"]


def write_generation(root: Path, label: str, port: int, **env_over: str) -> Path:
    release = root / label
    (release / "bridges" / "agy-bridge").mkdir(parents=True, exist_ok=True)
    (release / "bridges" / "agy-bridge" / "start.sh").write_text("#!/bin/bash\n")
    work, clean = release / "ws", release / "clean"
    env = {
        "AGY_BRIDGE_PORT": str(port), "AGY_BRIDGE_WORKSPACE": str(work), "AGY_WORKSPACE": str(work),
        "AGY_BRIDGE_ROOT": str(release / "bridges" / "agy-bridge"), "AGY_BRIDGE_CLEAN_HOME": str(clean),
        "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(root / "agy-dynamic-config.json"),
        "BRIDGE_EXIT_TIMEOUT_S": "180", "BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB": "1024",
    } | env_over
    path = root / f"{label}.plist"
    path.write_bytes(plistlib.dumps({
        "Label": label, "ExitTimeOut": 180, "EnvironmentVariables": env, "WorkingDirectory": str(work),
        "ProgramArguments": ["/bin/bash", str(release / "bridges" / "agy-bridge" / "start.sh")],
        "StandardOutPath": str(release / "bridges" / "agy-bridge" / "logs" / "bridge.out"),
        "StandardErrorPath": str(release / "bridges" / "agy-bridge" / "logs" / "bridge.err"),
    }))
    return path


@pytest.fixture
def host(tmp_path, monkeypatch):
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    control = tmp_path / "port.txt"
    control.write_bytes(b"19887\n")
    proxy = agents / "proxy.plist"
    proxy.write_bytes(plistlib.dumps({"Label": "proxy", "KeepAlive": True, "ProgramArguments": [
        "python3", "accept_proxy.py", "--listen-port", "9887", "--backend-port", "19887", "--control-file", str(control)]}))
    blue, green = write_generation(tmp_path, "agy-blue", 19887), write_generation(tmp_path, "agy-green", 19888)
    (agents / "agy-blue.plist").write_bytes(blue.read_bytes())
    config = bg.Config(control, proxy, blue, green, agents, "gui/1", 9887, 0.02, 0.001, 4096,
                       profile=AGY_PROFILE, pre_drain_timeout_s=0.5)
    instance = Host(config, tmp_path)
    monkeypatch.setattr(bg.os, "kill", instance.kill)
    monkeypatch.setenv("AGY_BRIDGE_KEY", "agy-secret")
    monkeypatch.delenv("BRIDGE_KEY", raising=False)
    monkeypatch.delenv("DROID_DSH_BRIDGE_KEY", raising=False)
    return instance


def bootouts(host: Host) -> list:
    return [e for e in host.events if e[:2] == ("launchctl", "bootout")]


def test_profiles_keep_hub_contract_and_agy_values() -> None:
    assert PROFILES["hub"] is HUB_PROFILE and HUB_PROFILE.public_port == 9882 and HUB_PROFILE.pre_drain_path is None
    assert (HUB_PROFILE.port_env, HUB_PROFILE.state_env, HUB_PROFILE.release_subpath) == ("BRIDGE_PORT", "BRIDGE_STATE_DIR", "")
    assert (AGY_PROFILE.public_port, AGY_PROFILE.port_env, AGY_PROFILE.state_env) == (9887, "AGY_BRIDGE_PORT", None)
    assert AGY_PROFILE.token_envs == ("AGY_BRIDGE_KEY",) and AGY_PROFILE.pre_drain_path == "/v1/drain"


def test_generation_requires_agy_dynamic_config_path_in_plist(tmp_path, monkeypatch) -> None:
    """Ключ динамического конфига agy обязан быть в plist поколения, а не только в общем env."""
    path = write_generation(tmp_path, "agy-blue", 19887, AGY_BRIDGE_DYNAMIC_CONFIG_PATH="")
    with pytest.raises(bg.RolloutError, match="AGY_BRIDGE_DYNAMIC_CONFIG_PATH"):
        _ = bg.generation(path, AGY_PROFILE)


def test_generation_accepts_agy_plist_with_dynamic_config_path(tmp_path, monkeypatch) -> None:
    path = write_generation(tmp_path, "agy-blue", 19887)
    gen = bg.generation(path, AGY_PROFILE)
    assert dict(gen.env)["AGY_BRIDGE_DYNAMIC_CONFIG_PATH"] == str(tmp_path / "agy-dynamic-config.json")


def test_agy_rollout_pre_drains_with_auth_before_bootout(host) -> None:
    host.rollout()
    assert host.routed_port == 19888
    assert host.drain_events()[0] == ("POST", 19887, "/v1/drain", "Bearer agy-secret")
    assert all(e[3] == "Bearer agy-secret" for e in host.drain_events())
    last_drain, boot = max(host.events.index(e) for e in host.drain_events()), host.events.index(bootouts(host)[0])
    assert last_drain < boot and bootouts(host) == [("launchctl", "bootout", "gui/1/agy-blue")]
    assert host.polls == 2


def test_pre_drain_http_failure_never_boots_out_old(host) -> None:
    host.drain_post_status = 500
    with pytest.raises(bg.RolloutError, match="phase C"):
        host.rollout()
    assert ("launchctl", "bootout", "gui/1/agy-blue") not in host.events


def test_pre_drain_timeout_never_boots_out_old(host) -> None:
    host.polls_until_done = 10**9
    with pytest.raises(bg.RolloutError):
        host.rollout()
    assert ("launchctl", "bootout", "gui/1/agy-blue") not in host.events
    assert host.polls >= 1


def test_overlapping_write_sets_stop_before_any_launchctl(host) -> None:
    write_generation(host.root, "agy-green", 19888, AGY_BRIDGE_CLEAN_HOME=str(host.root / "agy-blue" / "clean"))
    with pytest.raises(bg.RolloutError, match="write sets overlap"):
        host.rollout()
    assert not any(e[0] == "launchctl" for e in host.events)


def test_release_must_be_git_worktree_root(host) -> None:
    host.toplevel_override = str(host.root)
    with pytest.raises(bg.RolloutError, match="not a git worktree root"):
        host.rollout()
    assert not any(e[0] == "launchctl" for e in host.events)


def test_missing_required_env_is_rejected(host) -> None:
    plist = plistlib.loads(host.config.green_plist.read_bytes())
    del plist["EnvironmentVariables"]["AGY_BRIDGE_CLEAN_HOME"]
    host.config.green_plist.write_bytes(plistlib.dumps(plist))
    with pytest.raises(bg.RolloutError, match="invalid rollout files|AGY_BRIDGE_CLEAN_HOME"):
        host.rollout()


def test_low_free_memory_stops_before_phase_a(host) -> None:
    host.vm_stat = VM_LOW
    with pytest.raises(bg.RolloutError, match="free memory"):
        host.rollout()
    assert not any(e[0] == "launchctl" for e in host.events)


def test_memory_override_beats_plist_derived_threshold(host) -> None:
    host.vm_stat = VM_LOW
    host.rollout(min_free_memory_mb=1.0)
    assert host.routed_port == 19888


def test_agy_token_is_required(host, monkeypatch) -> None:
    monkeypatch.delenv("AGY_BRIDGE_KEY")
    with pytest.raises(bg.RolloutError, match="AGY_BRIDGE_KEY is required"):
        host.rollout()


def test_cli_profile_agy_uses_agy_public_port(host, monkeypatch, capsys) -> None:
    config = host.config
    for option in ("control_file", "proxy_plist", "blue_plist", "green_plist", "launch_agents"):
        monkeypatch.setenv(f"BRIDGE_ROLLOUT_{option.upper()}", str(getattr(config, option)))
    assert bg.main(["--dry-run", "--profile", "agy"]) == 0
    assert "agy-blue (19887) -> agy-green (19888)" in capsys.readouterr().out
    assert not host.drain_events()


def edit_plist(path: Path, mutate: Callable[[dict], None]) -> None:
    data = plistlib.loads(path.read_bytes())
    mutate(data)
    path.write_bytes(plistlib.dumps(data))


def test_direct_script_run_without_pythonpath_works(tmp_path) -> None:
    env = {**os.environ, "PYTHONPATH": ""}
    done = subprocess.run([sys.executable, str(REPO / "deploy" / "blue_green_rollout.py"), "--help"],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "usage:" in done.stdout


def test_rollout_checks_imports_with_deploy_only_pythonpath(tmp_path) -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO / "deploy")}
    done = subprocess.run([sys.executable, "-c", "import rollout_checks"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_notready_on_poll_is_retried_until_drain_completed(host) -> None:
    host.polls_until_done, host.fail_get_calls = 2, {2}
    host.rollout()
    assert host.routed_port == 19888 and host.polls == 2 and host.get_calls == 3
    assert max(host.events.index(e) for e in host.drain_events()) < host.events.index(bootouts(host)[0])


def test_persistent_notready_never_boots_out_old(host) -> None:
    host.get_always_fail = True
    with pytest.raises(bg.RolloutError):
        host.rollout()
    assert ("launchctl", "bootout", "gui/1/agy-blue") not in host.events
    assert host.get_calls >= 2


class Scripted:
    """Скриптованный `probe`: исключения поднимаются, последний шаг повторяется."""

    def __init__(self, *steps: object) -> None:
        self.steps, self.calls = list(steps), 0

    def probe(self, port, path, timeout, token="", data=None):
        self.calls += 1
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, Exception):
            raise step
        return step, ("", ""), False


def run_pre_drain(prober: Scripted, total_s: float = 0.2) -> None:
    pre_drain(prober, 1, "/v1/drain", "t", request_s=0.05, total_s=total_s, poll_s=0.001)


def test_pre_drain_retries_transient_notready_on_post_and_get() -> None:
    prober = Scripted(NotReady("x"), drain_body(False, 0, started=True), drain_body(False, 1), NotReady("y"),
                      drain_body(False, 1), drain_body(True, 0))
    run_pre_drain(prober)
    assert prober.calls == 6


@pytest.mark.parametrize("steps", [
    (NotReady("post down"),),
    (drain_body(False, 1), NotReady("get down")),
])
def test_pre_drain_persistent_notready_times_out(steps) -> None:
    with pytest.raises(bg.RolloutError, match="pre-drain timeout"):
        run_pre_drain(Scripted(*steps), total_s=0.05)


@pytest.mark.parametrize("bad", [
    drain_body(False, 1, active=False), drain_body(False, 1, active=None), drain_body(False, 1, active=-1),
    drain_body(True, 1), drain_body(True, 0, active_procs=1), drain_body(False, 1, drain_completed="yes"),
    drain_body(False, 1, state=None), drain_body(False, 1, active_http_turns=True),
    {k: v for k, v in drain_body(False, 1).items() if k != "active_procs"},
    {k: v for k, v in drain_body(True, 0).items() if k != "ok"}, drain_body(False, 1, draining=False), [], "done",
])
def test_pre_drain_rejects_invalid_status_contract(bad) -> None:
    accepted = drain_body(False, 1, started=True)
    for steps in ((bad,), (accepted, bad)):  # и ответ POST, и ответ GET проходят строгий парсер
        with pytest.raises(bg.RolloutError, match="pre-drain failed"):
            run_pre_drain(Scripted(*steps))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -1.0, 0.0])
@pytest.mark.parametrize("option", ["ready_timeout_s", "poll_interval_s", "pre_drain_timeout_s"])
def test_non_finite_or_non_positive_timeouts_stop_before_mutation(host, option, value) -> None:
    with pytest.raises(bg.RolloutError, match=option):
        host.rollout(**{option: value})
    assert host.events == []


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_invalid_min_free_memory_stops_before_mutation(host, value) -> None:
    with pytest.raises(bg.RolloutError, match="min_free_memory_mb"):
        host.rollout(min_free_memory_mb=value)
    assert host.events == []


def test_zero_min_free_memory_disables_threshold(host) -> None:
    host.vm_stat = VM_LOW
    host.rollout(min_free_memory_mb=0.0)
    assert host.routed_port == 19888


@pytest.mark.parametrize("key", ["BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB", "AGY_RESIDENT_MAX_RSS_MB"])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-1.0", "abc"])
def test_invalid_plist_memory_stops_before_launchctl(host, key, value) -> None:
    edit_plist(host.config.green_plist, lambda d: d["EnvironmentVariables"].update(
        {"BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB": "", key: value}))
    with pytest.raises(bg.RolloutError, match=key):
        host.rollout()
    assert not any(e[0] == "launchctl" for e in host.events)


def test_zero_plist_memory_disables_threshold(host) -> None:
    host.vm_stat = VM_LOW
    edit_plist(host.config.green_plist, lambda d: d["EnvironmentVariables"].update(
        {"BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB": "0.0"}))
    host.rollout()
    assert host.routed_port == 19888


def test_mismatched_bridge_root_is_rejected(host) -> None:
    other = host.root / "agy-green" / "bridges" / "other"
    edit_plist(host.config.green_plist, lambda d: d["EnvironmentVariables"].update({"AGY_BRIDGE_ROOT": str(other)}))
    with pytest.raises(bg.RolloutError, match="AGY_BRIDGE_ROOT"):
        host.rollout()
    assert not any(e[0] == "launchctl" for e in host.events)


def test_same_depth_entrypoint_in_other_subdir_is_rejected(host) -> None:
    wrong = host.root / "agy-green" / "other" / "service" / "start.sh"
    wrong.parent.mkdir(parents=True)
    wrong.write_text("#!/bin/bash\n")
    edit_plist(host.config.green_plist, lambda d: d["ProgramArguments"].__setitem__(1, str(wrong)))
    with pytest.raises(bg.RolloutError, match="entrypoint"):
        host.rollout()
    assert not any(e[0] == "launchctl" for e in host.events)


def test_missing_start_script_is_rejected(host) -> None:
    (host.root / "agy-green" / "bridges" / "agy-bridge" / "start.sh").unlink()
    with pytest.raises(bg.RolloutError, match="entrypoint"):
        host.rollout()
    assert not any(e[0] == "launchctl" for e in host.events)


def test_blue_and_green_sharing_one_release_are_rejected(host) -> None:
    blue_root = host.root / "agy-blue" / "bridges" / "agy-bridge"

    def share(data: dict) -> None:
        data["ProgramArguments"][1] = str(blue_root / "start.sh")
        data["EnvironmentVariables"]["AGY_BRIDGE_ROOT"] = str(blue_root)

    edit_plist(host.config.green_plist, share)
    with pytest.raises(bg.RolloutError, match="share one release"):
        host.rollout()
    assert not any(e[0] == "launchctl" for e in host.events)
