"""Hardened docker launch with independent policy re-check and bounded cleanup."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any

from . import token_guard
from .cleanup import make_container_name, remove_container_bounded
from .contracts import DecisionKind, DockerConfig, MountSpec, PolicyDecision, _real_home, load_docker_config
from .policy import evaluate_policy
from .slot_keepalive import KeepaliveStatus, ensure_slot_token_fresh, prepare_container_gemini_dir, sanitize_token_bytes
from .token_guard_runtime import prepare_persistent_runtime_dirs

type _PrevHandler = Callable[[int, FrameType | None], None] | int | signal.Handlers | None
_UNSAFE_PATH_CHARS = (",", '"', "\n", "\r", "\x00")


@dataclass
class _SignalState:
    terminated: bool = False
    sigterm: bool = False


def _persistent_dirs(decision: PolicyDecision) -> tuple[Path | None, Path | None]:
    raw_conv: object = getattr(decision, "conv_dir", None)
    raw_brain: object = getattr(decision, "brain_dir", None)
    return (
        raw_conv if isinstance(raw_conv, Path) else None,
        raw_brain if isinstance(raw_brain, Path) else None,
    )


def _reject_unsafe_path(value: str) -> None:
    if any(ch in value for ch in _UNSAFE_PATH_CHARS):
        raise ValueError("unsafe mount path")


def _mount_flag(m: MountSpec) -> list[str]:
    src, dst = str(m.source), str(m.destination)
    _reject_unsafe_path(src)
    _reject_unsafe_path(dst)
    spec = f"type=bind,src={src},dst={dst}"
    if not m.writable:
        spec += ",readonly"
    return ["--mount", spec]


def _base_flags(cfg: DockerConfig, decision: PolicyDecision, name: str) -> list[str]:
    return [
        cfg.docker_bin, "run", "--rm", "--init", "--interactive", "--pull=never",
        "--name", name, "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--workdir", str(decision.effective_cwd), "--read-only",
        "--tmpfs", f"/tmp:rw,mode=1777,size={cfg.tmpfs_size}",
        "--env", f"HOME={cfg.container_home}", "--env", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1",
    ]


def _label_flags(decision: PolicyDecision) -> list[str]:
    ident = decision.identity
    return ["--label", "agy.iso.managed=1", "--label", f"agy.iso.slot={ident.slot}",
            "--label", f"agy.iso.owner_pid={os.getpid()}", "--label", f"agy.iso.identity={ident.digest}"]


def _network_flags(cfg: DockerConfig) -> list[str]:
    flags = ["--add-host", "host.docker.internal:host-gateway", "--network", cfg.network]
    if cfg.use_proxy:
        flags += ["--env", f"HTTPS_PROXY={cfg.proxy_url}", "--env", f"HTTP_PROXY={cfg.proxy_url}",
                  "--env", "NO_PROXY=127.0.0.1,localhost"]
    return flags


@dataclass(frozen=True, slots=True)
class DockerArgvOptions:
    is_tty: bool = False
    extra_mounts: Sequence[MountSpec] = ()
    home_writable: bool = False
    container_gemini_dir: Path | None = None


def build_docker_argv(cfg: DockerConfig, decision: PolicyDecision, container_name: str,
                      cli_argv: Sequence[str], opts: DockerArgvOptions | None = None, **kw: Any) -> list[str]:
    eff = opts or DockerArgvOptions()
    is_tty = bool(kw.pop("is_tty", eff.is_tty))
    extra_mounts = tuple(kw.pop("extra_mounts", eff.extra_mounts))
    gem_dir = kw.pop("container_gemini_dir", eff.container_gemini_dir)
    home_rw_arg = kw.pop("home_writable", eff.home_writable)
    if kw:
        raise TypeError(f"unexpected keyword argument(s): {', '.join(sorted(kw))}")
    home_rw = False if gem_dir is not None else bool(home_rw_arg)
    _reject_unsafe_path(cfg.container_home)
    cmd = _base_flags(cfg, decision, container_name)
    if is_tty:
        cmd += ["--tty", "--env", "TERM"]
    cmd += _label_flags(decision)
    if decision.slot_home is not None:
        _reject_unsafe_path(str(decision.slot_home))
        cmd += _mount_flag(MountSpec(decision.slot_home, Path(cfg.container_home), writable=home_rw))
        if gem_dir is not None:
            conv_dir, brain_dir = _persistent_dirs(decision)
            if (conv_dir is None) != (brain_dir is None):
                raise ValueError("incomplete_persistent_state_dirs")
            _reject_unsafe_path(str(gem_dir))
            cmd += _mount_flag(MountSpec(gem_dir, Path(cfg.container_home) / ".gemini", writable=True))
            if conv_dir is not None and brain_dir is not None:
                _reject_unsafe_path(str(conv_dir))
                _reject_unsafe_path(str(brain_dir))
                cli_home = Path(cfg.container_home) / ".gemini/antigravity-cli"
                cmd += _mount_flag(MountSpec(conv_dir, cli_home / "conversations", writable=True))
                cmd += _mount_flag(MountSpec(brain_dir, cli_home / "brain", writable=True))
    for mount in (*decision.mounts, *extra_mounts):
        cmd += _mount_flag(mount)
    return cmd + _network_flags(cfg) + [cfg.image, *cli_argv]


def _install_handlers(cfg: DockerConfig, proc_box: list[subprocess.Popen[bytes] | None], name: str, state: _SignalState) -> dict[int, _PrevHandler]:
    def handler(signum: int, _frame: FrameType | None) -> None:
        state.terminated = True
        state.sigterm = state.sigterm or signum == signal.SIGTERM
        proc = proc_box[0]
        if proc is not None and proc.poll() is None:
            proc.terminate()
        _ = remove_container_bounded(cfg.docker_bin, name, timeout_s=cfg.cleanup_timeout_s, retry_interval_s=cfg.cleanup_retry_interval_s)
    previous: dict[int, _PrevHandler] = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        previous[sig] = signal.signal(sig, handler)
    return previous


def _restore_handlers(previous: Mapping[int, _PrevHandler]) -> None:
    for sig, handler in previous.items():
        _ = signal.signal(sig, handler)


def _reap(proc: subprocess.Popen[bytes], cfg: DockerConfig, name: str) -> None:
    if proc.poll() is None:
        proc.terminate()
    _ = remove_container_bounded(cfg.docker_bin, name, timeout_s=cfg.cleanup_timeout_s, retry_interval_s=cfg.cleanup_retry_interval_s)
    _ = proc.wait()


def _supervise(cfg: DockerConfig, docker_cmd: Sequence[str], name: str) -> int:
    state = _SignalState()
    proc_box: list[subprocess.Popen[bytes] | None] = [None]
    previous = _install_handlers(cfg, proc_box, name, state)
    try:
        started = subprocess.Popen(list(docker_cmd))
        proc_box[0] = started
        _ = started.wait()
    finally:
        _restore_handlers(previous)
        proc = proc_box[0]
        if proc is not None and (state.terminated or proc.poll() is None):
            _reap(proc, cfg, name)
    proc = proc_box[0]
    if proc is None:
        return 1
    if state.sigterm:
        return 143
    return proc.returncode if proc.returncode is not None else 1


def _prepare_guard(cfg: DockerConfig, decision: PolicyDecision, eff_env: Mapping[str, str]):
    mode = eff_env.get("AGY_DOCKER_TOKEN_GUARD", "snapshot").strip().lower() or "snapshot"
    if mode in ("off", "check_only"):
        _ = sys.stderr.write("agy-docker-launcher WARN: TOKEN_GUARD_DISABLED\n")
        if mode == "check_only":
            try:
                token_guard.check_slot(cfg, decision.identity.slot)
            except (ValueError, OSError) as exc:
                _ = sys.stderr.write(f"agy-docker-launcher REFUSE: {exc}\n")
                return None, 78
        return None, 0
    if mode != "snapshot":
        _ = sys.stderr.write("agy-docker-launcher REFUSE: TOKEN_GUARD_MODE_INVALID\n")
        return None, 78
    if decision.slot_home is None:
        return None, 0
    try:
        root = eff_env.get("AGY_DOCKER_TOKEN_SNAPSHOT_ROOT")
        snap_root = Path(root or (cfg.launch_root / "token-snapshots"))
        snap_root.mkdir(parents=True, exist_ok=True)
        snap_root.chmod(0o700)
        rw = eff_env.get("AGY_DOCKER_TOKEN_SNAPSHOT_RW") == "1"
        return token_guard.create_snapshot(decision.slot_home, snap_root, snapshot_rw=rw, sanitize_fn=sanitize_token_bytes), 0
    except ValueError as exc:
        _ = sys.stderr.write(f"agy-docker-launcher REFUSE: {exc}\n")
        return None, 78
    except OSError:
        _ = sys.stderr.write("agy-docker-launcher REFUSE: TOKEN_SNAPSHOT_UNAVAILABLE\n")
        return None, 74


def _prepare_slot_gemini(decision: PolicyDecision, env: Mapping[str, str], real_home: Path | None = None) -> Path | None:
    slot_home = decision.slot_home
    if slot_home is None:
        return None
    home = real_home if real_home is not None else _real_home(env)
    skip = env.get("AGY_DOCKER_SKIP_KEEPALIVE") == "1" or env.get("AGY_DOCKER_KEEPALIVE_OFF") == "1"
    if not skip:
        raw_root = env.get("ANTIGRAVITY_ACCOUNT_SWITCH_STATE_DIR", "").strip() or env.get("AGY_AUTH_ROOT", "").strip()
        auth_root = Path(raw_root) if raw_root else home / ".config" / "antigravity-account-switch"
        res = ensure_slot_token_fresh(decision.identity.slot, slot_home, threshold_s=3000.0, auth_root=auth_root, real_home=home)
        if res.status is KeepaliveStatus.ERROR:
            raise ValueError(f"slot keepalive failed: {res.reason}")
    if skip and not (slot_home / ".gemini" / "jetski-standalone-oauth-token").exists():
        directory = Path(tempfile.mkdtemp(prefix="agy-gemini-empty-"))
    else:
        directory = prepare_container_gemini_dir(slot_home)
    try:
        os.chmod(directory, 0o700)
        has_token = (directory / "jetski-standalone-oauth-token").exists()
        has_persistent = all(d is not None for d in _persistent_dirs(decision))
        if has_token or has_persistent:
            cli_dir = directory / "antigravity-cli"
            cli_dir.mkdir(mode=0o700, exist_ok=True)
            if has_persistent:
                (cli_dir / "conversations").mkdir(mode=0o700, exist_ok=True)
                (cli_dir / "brain").mkdir(mode=0o700, exist_ok=True)
            if has_token:
                (cli_dir / "antigravity-oauth-token").symlink_to("../jetski-standalone-oauth-token")
        return directory
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def _prepare_persistent_state(decision: PolicyDecision) -> int:
    if decision.slot_home is None:
        return 0
    conv_dir, brain_dir = _persistent_dirs(decision)
    if (conv_dir is None) != (brain_dir is None):
        _ = sys.stderr.write("agy-docker-launcher REFUSE: incomplete_persistent_state_dirs\n")
        return 126
    if conv_dir is not None and brain_dir is not None:
        try:
            prepare_persistent_runtime_dirs(decision.slot_home, conv_dir, brain_dir)
        except (ValueError, OSError) as exc:
            _ = sys.stderr.write(f"agy-docker-launcher REFUSE: {exc}\n")
            return 126
    return 0


def run_launcher(argv: Sequence[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None) -> int:
    eff_env = dict(os.environ if env is None else env)
    cfg = load_docker_config(eff_env)
    decision = evaluate_policy(cfg, (Path.cwd() if cwd is None else cwd).resolve(), argv)
    if decision.kind is not DecisionKind.DOCKER:
        _ = sys.stderr.write(f"agy-docker-launcher REFUSE: {decision.reason.value}\n")
        return 126
    expected = eff_env.get("AGY_DOCKER_EXPECTED_ID", "").strip()
    if expected and expected != decision.identity.digest:
        _ = sys.stderr.write("agy-docker-launcher stale_selection: identity mismatch\n")
        return 75
    snap = None
    container_gemini_dir: Path | None = None
    try:
        try:
            container_gemini_dir = _prepare_slot_gemini(decision, eff_env, cfg.real_home)
        except (OSError, ValueError) as exc:
            _ = sys.stderr.write(f"agy-docker-launcher REFUSE: {exc}\n")
            return 75
        persist_code = _prepare_persistent_state(decision)
        if persist_code:
            return persist_code
        snap, code = _prepare_guard(cfg, decision, eff_env)
        if code:
            return code
        if decision.effective_cwd == cfg.sandbox_dir.resolve():
            decision.effective_cwd.mkdir(parents=True, exist_ok=True)
        name = make_container_name(decision.identity.slot, os.getpid(), cfg.name_random_bytes)
        opts = DockerArgvOptions(is_tty=sys.stdin.isatty() and sys.stdout.isatty(), extra_mounts=snap.mounts(cfg.container_home) if snap is not None else (), home_writable=False, container_gemini_dir=container_gemini_dir)
        return _supervise(cfg, build_docker_argv(cfg, decision, name, argv, opts), name)
    finally:
        try:
            if snap is not None:
                snap.cleanup()
        finally:
            if container_gemini_dir is not None:
                shutil.rmtree(container_gemini_dir, ignore_errors=True)
