"""Hardened docker argv, supervised launch and bounded container cleanup."""
# pyright: reportMissingImports=false

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from docker_launcher.agy_docker import cleanup, contracts, launch, policy, selection
from docker_launcher.agy_docker.contracts import DecisionKind, load_docker_config
from docker_launcher.agy_docker.policy import evaluate_policy
from docker_launcher.agy_docker.slot_keepalive import sanitize_token_bytes

_REAL_POPEN = subprocess.Popen
SLOT = "slot-a"
TOKEN = ".gemini/jetski-standalone-oauth-token"

def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path
def _git_init(repo: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo
def _make_slot(slot: Path) -> None:
    _ = _mkdir(slot.parent), _mkdir(slot), _mkdir(slot / ".gemini")
    token = slot / TOKEN
    token.write_text('{"access_token": "tok-test", "refresh_token": "ref-test", "token_type": "Bearer", "expiry": 4102444800}\n')
    token.chmod(0o600)
    alias = _mkdir(slot / ".gemini" / "antigravity-cli") / "antigravity-oauth-token"
    if not alias.is_symlink():
        alias.symlink_to("../jetski-standalone-oauth-token")
def _setup_env(tmp_path: Path) -> dict[str, str]:
    root = tmp_path.resolve()
    home, bridge, launch_root = (_mkdir(root / n) for n in ("home", "bridge", "launch"))
    _mkdir(bridge / "workspace")
    host_cli = root / "host-cli"
    host_cli.write_text("#!/bin/sh\nexit 0\n")
    host_cli.chmod(0o700)
    env = {"HOME": str(home), "AGY_REAL_HOME": str(home), "AGY_BRIDGE_ROOT": str(bridge),
           "AGY_LAUNCH_ROOT": str(launch_root), "AGY_HOST_CLI": str(host_cli), "AGY_DOCKER_IMAGE": "test-img:1"}
    auth_root = _mkdir(Path(env["AGY_REAL_HOME"]) / ".config" / "antigravity-account-switch")
    (auth_root / "state.json").write_text('{"active_id": "host-other-slot"}\n')
    for base in (launch_root, bridge, home / ".config/agy-launch"):
        _mkdir(base)
        (base / "cli-slot").write_text(SLOT + "\n")
        (base / "image-id").write_text("test-img:1\n")
    cfg = load_docker_config(env)
    slots = [b / "docker-slots" / SLOT for b in (bridge, launch_root, home, root, home / ".gemini")]
    slots.append(home / ".config/agy-launch/docker-slots" / SLOT)
    for name in getattr(cfg, "__dataclass_fields__", {}):
        value = getattr(cfg, name)
        if isinstance(value, Path) and "slots" in name:
            slots.append(value if value.name == SLOT else value / SLOT)
    for slot in slots:
        _make_slot(slot)
    snap = selection.read_slot_snapshot(cfg)
    if snap.slot_dir is not None:
        _make_slot(snap.slot_dir)
    return env
def _workspace(cfg: object, env: dict[str, str]) -> Path:
    for name in getattr(cfg, "__dataclass_fields__", {}):
        value = getattr(cfg, name)
        if isinstance(value, Path) and value.name == "workspace":
            return value.resolve()
    return Path(env["AGY_BRIDGE_ROOT"]) / "workspace"
def _zc_dir(ws: Path) -> Path:
    return ws / "runtime" / "agy-zc-static-cwd"
def _mount_spec(source: Path, writable: bool) -> Any:
    for mod in (contracts, policy, launch):
        cls = getattr(mod, "MountSpec", None)
        if cls is not None:
            return cls(source, source, writable)
    raise AssertionError("MountSpec type not found")
def _fake_docker(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-docker"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    return script
def _ps_line(name: str, pid: int) -> str:
    for sep in ("\t", " ", "|", ","):
        line = f"{name}{sep}{pid}"
        if cleanup._parse_ps_line(line) == (name, pid):
            return line
    raise AssertionError("unparsable ps line")
def _is_docker(cmd: list[str]) -> bool:
    return bool(cmd) and str(cmd[0]).endswith("docker")
def _no_popen(cmd: list[str], *a: Any, **k: Any) -> Any:
    if not _is_docker(cmd):
        return _REAL_POPEN(cmd, *a, **k)
    raise AssertionError("docker must not be spawned")

class _Proc:
    def __init__(self, sig: int | None = None) -> None:
        self.sig = sig
        self.returncode: int | None = None
    def poll(self) -> int | None:
        return self.returncode
    def terminate(self) -> None:
        self.returncode = -15
    def wait(self) -> int:
        if self.sig is not None and self.returncode is None:
            signal.raise_signal(self.sig)
            time.sleep(0.05)
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

def test_build_docker_argv_is_hardened(tmp_path: Path) -> None:
    env = _setup_env(tmp_path)
    cfg, repo = load_docker_config(env), _git_init(_mkdir(Path(env["AGY_REAL_HOME"]) / "projects/repo"))
    dec = evaluate_policy(cfg, repo, [])
    cmd = launch.build_docker_argv(cfg, dec, "agy-name", ["--help"], launch.DockerArgvOptions(is_tty=False))
    assert cmd[:2] == [cfg.docker_bin, "run"]
    for flag in ("--rm", "--init", "--read-only", "--tmpfs", "--pull=never"):
        assert flag in cmd
    assert cmd[cmd.index("--name") + 1] == "agy-name"
    assert cmd[cmd.index("--cap-drop") + 1] == "ALL"
    assert cmd[cmd.index("--security-opt") + 1] == "no-new-privileges"
    assert "agy.iso.managed=1" in cmd
    assert f"agy.iso.slot={dec.identity.slot}" in cmd
    assert f"agy.iso.owner_pid={os.getpid()}" in cmd
    assert "--tty" not in cmd and cmd[-2:] == [cfg.image, "--help"]
    assert launch.DockerArgvOptions().home_writable is False
    assert dec.slot_home is not None
    default = launch.build_docker_argv(cfg, dec, "agy-name", ["--help"])
    mounts = [default[i + 1] for i, tok in enumerate(default) if tok == "--mount"]
    assert any(f"src={dec.slot_home}," in mount and mount.endswith(",readonly") for mount in mounts)
    tty = launch.build_docker_argv(cfg, dec, "agy-name", ["--help"], is_tty=True)
    explicit = launch.build_docker_argv(cfg, dec, "agy-name", ["--help"], launch.DockerArgvOptions(is_tty=True))
    assert "--tty" in tty and tty == explicit
    assert "--tty" not in launch.build_docker_argv(cfg, dec, "agy-name", ["--help"], is_tty=False)
    with pytest.raises(TypeError):
        launch.build_docker_argv(cfg, dec, "agy-name", ["--help"], unknown_kw=1)  # pyright: ignore[reportCallIssue]

@pytest.mark.parametrize("case", ["zc", "sandbox", "git"])
def test_build_docker_argv_mounts(tmp_path: Path, case: str) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    ws, home = _workspace(cfg, env), Path(env["AGY_REAL_HOME"])
    cwd = {"zc": _zc_dir(ws), "sandbox": ws, "git": _mkdir(home / "projects/repo")}[case]
    if case == "git":
        _git_init(cwd)
    source, writable = cfg.sandbox_dir.resolve() if case == "sandbox" else cwd, case != "zc"
    _mkdir(cwd)
    dec = evaluate_policy(cfg, cwd, [])
    assert dec.kind is DecisionKind.DOCKER
    cmd = launch.build_docker_argv(cfg, dec, "agy-name", ["--help"])
    mounts = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--mount"]
    spec = f"type=bind,src={source},dst={source}" + ("" if writable else ",readonly")
    assert spec in mounts
    joined = " ".join(mounts)
    assert f"src={ws}," not in joined and f"src={home}," not in joined

def test_mount_flag_rejects_csv_injection() -> None:
    """P2-RW-001: commas/quotes in mount paths must raise, never inject CSV."""
    comma, quote = Path("/allowed/x,src=/etc,dst=/pwn"), Path('/allowed/x"y')
    for spec in (_mount_spec(comma, True), _mount_spec(quote, False)):
        with pytest.raises(ValueError):
            launch._mount_flag(spec)

def test_launcher_refuses_non_docker_and_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _setup_env(tmp_path)
    cfg, repo = load_docker_config(env), _git_init(_mkdir(Path(env["AGY_REAL_HOME"]) / "projects/repo"))
    monkeypatch.setattr(launch.subprocess, "Popen", _no_popen)
    env["AGY_DOCKER_EXPECTED_ID"] = "stale-digest"
    assert launch.run_launcher([], cwd=repo, env=env) == 75
    env.pop("AGY_DOCKER_EXPECTED_ID")
    env["AGY_DOCKER_MODE"] = "off"
    assert launch.run_launcher([], cwd=_workspace(cfg, env), env=env) == 126

def test_launcher_normal_exit_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _setup_env(tmp_path)
    env["AGY_DOCKER_TOKEN_GUARD"] = "snapshot"
    cfg, repo = load_docker_config(env), _git_init(_mkdir(Path(env["AGY_REAL_HOME"]) / "projects/repo"))
    dec = evaluate_policy(cfg, repo, [])
    assert dec.slot_home is not None
    made: list[list[str]] = []
    def _popen(cmd: list[str], *a: Any, **k: Any) -> Any:
        if not _is_docker(cmd):
            return _REAL_POPEN(cmd, *a, **k)
        made.append(cmd)
        mounts = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--mount"]
        parsed = [dict(part.split("=", 1) for part in m.split(",") if "=" in part) for m in mounts]
        home = next(m["dst"] for m in parsed if m.get("src") == str(dec.slot_home))
        assert f"type=bind,src={dec.slot_home},dst={home},readonly" in mounts
        overlay = next(m for m in parsed if m.get("dst") == f"{home}/.gemini")
        assert "readonly" not in mounts[parsed.index(overlay)].split(",")
        alias = Path(overlay["src"]) / "antigravity-cli/antigravity-oauth-token"
        assert alias.is_symlink() and os.readlink(alias) == "../jetski-standalone-oauth-token"
        assert dec.slot_home is not None
        snapshot = next(m for m in parsed if m.get("dst") == f"{home}/{TOKEN}")
        assert Path(snapshot["src"]).read_bytes() == sanitize_token_bytes((dec.slot_home / TOKEN).read_bytes())
        assert snapshot["src"] != str(dec.slot_home / TOKEN)
        assert all(m.get("src") != str(dec.slot_home / ".gemini/antigravity-cli") for m in parsed)
        return _Proc()
    monkeypatch.setattr(launch.subprocess, "Popen", _popen)
    assert launch.run_launcher(["--help"], cwd=repo, env=env) == 0
    assert made[0][0] == cfg.docker_bin and "--rm" in made[0]

@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_launcher_signal_removes_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sig: int) -> None:
    env = _setup_env(tmp_path)
    repo = _git_init(_mkdir(Path(env["AGY_REAL_HOME"]) / "projects/repo"))
    removed: list[str] = []
    def _popen(cmd: list[str], *a: Any, **k: Any) -> Any:
        if not _is_docker(cmd):
            return _REAL_POPEN(cmd, *a, **k)
        return _Proc(sig)
    def _remove(_bin: str, name: str, **_k: object) -> bool:
        removed.append(name)
        return True
    monkeypatch.setattr(launch.subprocess, "Popen", _popen)
    monkeypatch.setattr(launch, "remove_container_bounded", _remove)
    code = launch.run_launcher([], cwd=repo, env=env)
    assert removed and all(len(n) <= 63 for n in removed)
    assert code == (143 if sig == signal.SIGTERM else -15)

def test_container_name_is_safe() -> None:
    name = cleanup.make_container_name(SLOT, 4321)
    assert len(name) <= 63 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
    assert "4321" in name and SLOT in name
    long = cleanup.make_container_name("../" + "x" * 200, 7)
    assert len(long) <= 63 and "/" not in long
    n1, n2 = cleanup.make_container_name("a" * 80, 4242), cleanup.make_container_name("a" * 80, 4242)
    assert n1 != n2
    for uniq in (n1, n2):
        assert len(uniq) <= 63 and "-4242-" in uniq
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", uniq)
        assert re.search(r"[-_.][0-9a-fA-F]{4,}$", uniq)
    name = cleanup.make_container_name("slot", 123, random_bytes=32)
    assert len(name) <= 63 and "-123-" in name
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
    tail = re.search(r"[0-9a-fA-F]+$", name)
    assert tail is not None and tail.group(0) != ""

def test_remove_container_missing_is_success(tmp_path: Path) -> None:
    docker = _fake_docker(tmp_path, 'echo "Error: No such container: gone" >&2; exit 1')
    ok = cleanup.remove_container_bounded(str(docker), "gone", timeout_s=2.0, retry_interval_s=0.01)
    assert ok is True

def test_remove_container_retries_transient(tmp_path: Path) -> None:
    count, err = tmp_path / "count", "Error response from daemon: temporary daemon error"
    body = (f'n=$(cat "{count}" 2>/dev/null || echo 0)\nn=$((n + 1))\necho "$n" > "{count}"\n'
            f'if [ "$n" -lt 3 ]; then echo "{err}" >&2; exit 1; fi\necho removed\n')
    docker = _fake_docker(tmp_path, body)
    assert cleanup.remove_container_bounded(str(docker), "c1", timeout_s=5.0, retry_interval_s=0.01) is True and int(count.read_text().strip()) >= 3

def test_reap_orphan_containers(tmp_path: Path) -> None:
    dead, live = cleanup.make_container_name(SLOT, 999999999), cleanup.make_container_name(SLOT, os.getpid())
    listing = tmp_path / "ps.txt"
    listing.write_text(_ps_line(dead, 999999999) + "\n" + _ps_line(live, os.getpid()))
    docker = _fake_docker(tmp_path, f'if [ "$1" = "ps" ]; then cat "{listing}"; exit 0; fi\nexit 0')
    removed = cleanup.reap_orphan_containers(str(docker), timeout_s=5.0)
    assert dead in removed and live not in removed

def test_prepare_slot_gemini_prefers_cfg_real_home_over_overridden_home(tmp_path: Path) -> None:
    slot, real = tmp_path / "slot", tmp_path / "real"
    _make_slot(slot)
    (_mkdir(real / ".config/antigravity-account-switch") / "state.json").write_text('{"active_id": "host-other-slot"}\n')
    decision = type("D", (), {"slot_home": slot, "identity": type("I", (), {"slot": SLOT})})()
    out = launch._prepare_slot_gemini(decision, {"HOME": str(_mkdir(tmp_path / "agy-home"))}, real_home=real)  # pyright: ignore
    assert out is not None and launch.shutil.rmtree(out) is None
