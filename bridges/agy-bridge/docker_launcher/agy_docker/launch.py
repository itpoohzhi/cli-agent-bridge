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

from .cleanup import make_container_name, remove_container_bounded
from .contracts import (
    DecisionKind,
    DockerConfig,
    MountSpec,
    PolicyDecision,
    load_docker_config,
)
from .policy import evaluate_policy
from .slot_keepalive import (
    KeepaliveStatus,
    ensure_slot_token_fresh,
    prepare_container_gemini_dir,
)

type _PrevHandler = Callable[[int, FrameType | None], None] | int | signal.Handlers | None

# Docker parses --mount as CSV (encoding/csv, last-wins duplicate keys), so a
# comma or double quote can inject extra fields; CR/LF/NUL break the record.
_UNSAFE_PATH_CHARS = (",", '"', "\n", "\r", "\x00")


@dataclass
class _SignalState:
    terminated: bool = False
    sigterm: bool = False


def _reject_unsafe_path(value: str) -> None:
    """Fail closed on any character that could break Docker --mount CSV parsing."""
    if any(ch in value for ch in _UNSAFE_PATH_CHARS):
        raise ValueError("unsafe mount path")


def _mount_flag(m: MountSpec) -> list[str]:
    """CSV-encode one bind mount; refuse paths that could break the CSV."""
    src = str(m.source)
    dst = str(m.destination)
    _reject_unsafe_path(src)
    _reject_unsafe_path(dst)
    spec = f"type=bind,src={src},dst={dst}"
    if not m.writable:
        spec += ",readonly"
    return ["--mount", spec]


def _base_flags(cfg: DockerConfig, decision: PolicyDecision, name: str) -> list[str]:
    return [
        cfg.docker_bin,
        "run",
        "--rm",
        "--init",
        "--interactive",
        "--pull=never",
        "--name",
        name,
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--workdir",
        str(decision.effective_cwd),
        "--read-only",
        "--tmpfs",
        f"/tmp:rw,mode=1777,size={cfg.tmpfs_size}",
        "--env",
        f"HOME={cfg.container_home}",
        "--env",
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1",
    ]


def _label_flags(decision: PolicyDecision) -> list[str]:
    ident = decision.identity
    return [
        "--label",
        "agy.iso.managed=1",
        "--label",
        f"agy.iso.slot={ident.slot}",
        "--label",
        f"agy.iso.owner_pid={os.getpid()}",
        "--label",
        f"agy.iso.identity={ident.digest}",
    ]


def _network_flags(cfg: DockerConfig) -> list[str]:
    flags = [
        "--add-host",
        "host.docker.internal:host-gateway",
        "--network",
        cfg.network,
    ]
    if cfg.use_proxy:
        flags += [
            "--env",
            f"HTTPS_PROXY={cfg.proxy_url}",
            "--env",
            f"HTTP_PROXY={cfg.proxy_url}",
            "--env",
            "NO_PROXY=127.0.0.1,localhost",
        ]
    return flags


def build_docker_argv(
    cfg: DockerConfig,
    decision: PolicyDecision,
    container_name: str,
    cli_argv: Sequence[str],
    *,
    is_tty: bool = False,
    container_gemini_dir: Path | None = None,
) -> list[str]:
    """Assemble the read-only, cap-dropped docker argv for one CLI run."""
    _reject_unsafe_path(cfg.container_home)
    cmd = _base_flags(cfg, decision, container_name)
    if is_tty:
        cmd += ["--tty", "--env", "TERM"]
    cmd += _label_flags(decision)
    if decision.slot_home is not None:
        _reject_unsafe_path(str(decision.slot_home))
        cmd += _mount_flag(
            MountSpec(decision.slot_home, Path(cfg.container_home), writable=False)
        )
        if container_gemini_dir is not None:
            _reject_unsafe_path(str(container_gemini_dir))
            cmd += _mount_flag(
                MountSpec(
                    container_gemini_dir, Path(cfg.container_home) / ".gemini",
                    writable=True,
                )
            )
    for mount in decision.mounts:
        cmd += _mount_flag(mount)
    cmd += _network_flags(cfg)
    cmd += [cfg.image, *cli_argv]
    return cmd


def _install_handlers(
    cfg: DockerConfig,
    proc_box: list[subprocess.Popen[bytes] | None],
    name: str,
    state: _SignalState,
) -> dict[int, _PrevHandler]:
    def handler(signum: int, _frame: FrameType | None) -> None:
        state.terminated = True
        state.sigterm = state.sigterm or signum == signal.SIGTERM
        proc = proc_box[0]
        if proc is not None and proc.poll() is None:
            proc.terminate()
        _ = remove_container_bounded(
            cfg.docker_bin,
            name,
            timeout_s=cfg.cleanup_timeout_s,
            retry_interval_s=cfg.cleanup_retry_interval_s,
        )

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
    _ = remove_container_bounded(
        cfg.docker_bin,
        name,
        timeout_s=cfg.cleanup_timeout_s,
        retry_interval_s=cfg.cleanup_retry_interval_s,
    )
    _ = proc.wait()


def _supervise(cfg: DockerConfig, docker_cmd: Sequence[str], name: str) -> int:
    """Run docker as a child and guarantee no zombie or orphan container."""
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
    code = proc.returncode
    if state.sigterm:
        return 143
    return code if code is not None else 1


def _prepare_slot_gemini(
    decision: PolicyDecision, env: Mapping[str, str]
) -> Path | None:
    """Always mask slot credentials with an ephemeral, sanitized directory."""
    slot_home = decision.slot_home
    if slot_home is None:
        return None
    skip_keepalive = (
        env.get("AGY_DOCKER_SKIP_KEEPALIVE") == "1"
        or env.get("AGY_DOCKER_KEEPALIVE_OFF") == "1"
    )
    if skip_keepalive:
        token_path = slot_home / ".gemini" / "jetski-standalone-oauth-token"
        if token_path.exists():
            return prepare_container_gemini_dir(slot_home)
        directory = Path(tempfile.mkdtemp(prefix="agy-gemini-empty-"))
        os.chmod(directory, 0o700)
        return directory
    auth_root = (
        Path(env.get("AGY_REAL_HOME") or env.get("HOME") or Path.home())
        / ".config" / "agy-auth"
    )
    res = ensure_slot_token_fresh(
        decision.identity.slot, slot_home, threshold_s=3000.0, auth_root=auth_root
    )
    if res.status is KeepaliveStatus.ERROR:
        raise ValueError(f"slot keepalive failed: {res.reason}")
    return prepare_container_gemini_dir(slot_home)


def run_launcher(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Re-evaluate policy independently, then launch docker under supervision."""
    eff_env = dict(os.environ if env is None else env)
    cfg = load_docker_config(eff_env)
    work_cwd = (Path.cwd() if cwd is None else cwd).resolve()
    decision = evaluate_policy(cfg, work_cwd, argv)
    if decision.kind is not DecisionKind.DOCKER:
        _ = sys.stderr.write(f"agy-docker-launcher REFUSE: {decision.reason.value}\n")
        return 126
    expected = eff_env.get("AGY_DOCKER_EXPECTED_ID", "").strip()
    if expected and expected != decision.identity.digest:
        _ = sys.stderr.write("agy-docker-launcher stale_selection: identity mismatch\n")
        return 75
    try:
        container_gemini_dir = _prepare_slot_gemini(decision, eff_env)
    except (OSError, ValueError) as exc:
        _ = sys.stderr.write(f"agy-docker-launcher REFUSE: {exc}\n")
        return 75
    try:
        if decision.effective_cwd == cfg.sandbox_dir.resolve():
            decision.effective_cwd.mkdir(parents=True, exist_ok=True)
        name = make_container_name(decision.identity.slot, os.getpid(), cfg.name_random_bytes)
        is_tty = sys.stdin.isatty() and sys.stdout.isatty()
        docker_cmd = build_docker_argv(
            cfg, decision, name, argv, is_tty=is_tty,
            container_gemini_dir=container_gemini_dir,
        )
        return _supervise(cfg, docker_cmd, name)
    finally:
        if container_gemini_dir is not None:
            shutil.rmtree(container_gemini_dir, ignore_errors=True)
