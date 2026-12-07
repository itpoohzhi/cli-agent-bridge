"""Shared contracts and env-driven configuration for the agy docker bridge."""

from __future__ import annotations

import json
import math
import os
import pwd
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import cast

from runtime_state.config import load_runtime_state_config
from runtime_state.contracts import RuntimeStateConfig, RuntimeStatePlan

_MIN_DURATION_S: float = 0.01
_MAX_DURATION_S: float = 600.0
_MIN_NAME_BYTES: int = 1
_MAX_NAME_BYTES: int = 12
_IMAGE_RE = re.compile(r"[A-Za-z0-9._/:@-]+")
# Substrings marking a sandbox-injected HOME (never the operator's real home).
_SANDBOX_HOME_MARKERS: tuple[str, ...] = ("/agy-home", "/tmp/zc-", "/zc-agy-", "/light-loop-")


class DecisionKind(str, Enum):
    """Dispatch target kind."""

    DOCKER = "docker"
    HOST = "host"
    DENY = "deny"


class FallbackReason(str, Enum):
    """Why a docker dispatch fell back to host (or was denied)."""

    NONE = "none"
    MODE_OFF = "mode_off"
    NO_SLOT = "no_slot"
    SLOT_UNPROVISIONED = "slot_unprovisioned"
    IMAGE_UNCONFIGURED = "image_unconfigured"
    CWD_INELIGIBLE = "cwd_ineligible"
    INVALID_SLOT = "invalid_slot"
    SLOT_UNSAFE = "slot_unsafe"
    UNSAFE_ADD_DIR = "unsafe_add_dir"
    STALE_SELECTION = "stale_selection"
    AUDIT_UNSAFE = "audit_unsafe"
    STATE_PATH_UNSAFE = "state_path_unsafe"
    RECURSION_REFUSED = "recursion_refused"
    SEAT_HOST_REFUSED = "seat_host_refused"


@dataclass(frozen=True)
class DockerConfig:
    """Resolved bridge configuration (all operational knobs come from env)."""

    bridge_root: Path
    real_home: Path
    launch_root: Path
    workspace: Path
    sandbox_dir: Path
    slots_root: Path
    slot_file: Path
    dispatch_log: Path
    mode: str
    launcher_bin: Path
    host_cli: Path
    docker_bin: str
    image: str
    container_home: str
    extra_deny_roots: tuple[Path, ...]
    use_proxy: bool
    proxy_url: str
    network: str
    tmpfs_size: str
    cleanup_timeout_s: float
    cleanup_retry_interval_s: float
    name_random_bytes: int
    extra_deny_roots_valid: bool = True
    runtime_state: RuntimeStateConfig = field(
        default_factory=lambda: RuntimeStateConfig(
            enabled=False, root=Path("/tmp/runtime-state-disabled")
        )
    )
    require_slot: bool = False
    ephemeral_state: bool = False
    tmpdir: Path | None = None


@dataclass(frozen=True)
class SlotSnapshot:
    """Immutable view of the current CLI slot selection."""

    raw_slot: str
    slot: str
    slot_dir: Path | None
    token_path: Path | None
    slot_generation: str
    selection_epoch: str
    error_reason: FallbackReason
    deny: bool
    runtime_state_plan: RuntimeStatePlan | None = None


@dataclass(frozen=True)
class RuntimeIdentity:
    """Runtime identity used for checkpoint/reuse decisions."""

    mode: str
    slot: str
    slot_generation: str
    selection_epoch: str
    config_digest: str
    digest: str

    @property
    def slot_sig(self) -> str:
        if self.mode != "docker":
            return "host"
        return f"docker:{self.slot}:{self.selection_epoch}:{self.slot_generation}"


@dataclass(frozen=True)
class MountSpec:
    """A single bind mount request."""

    source: Path
    destination: Path
    writable: bool

    @property
    def readonly(self) -> bool:
        return not self.writable

    @property
    def target(self) -> Path:
        return self.destination


@dataclass(frozen=True)
class PolicyDecision:
    """Outcome of policy evaluation for one dispatch."""

    kind: DecisionKind
    reason: FallbackReason
    identity: RuntimeIdentity
    requested_cwd: Path
    effective_cwd: Path
    mounts: tuple[MountSpec, ...]
    slot_home: Path | None
    conv_dir: Path | None
    brain_dir: Path | None
    allow_host_checkpoint: bool
    detail: str = ""
    runtime_state_plan: RuntimeStatePlan | None = None
    process_identity: str = ""


class AuditWriteError(RuntimeError):
    """Raised when the dispatch audit log cannot be written safely."""


def _text(src: Mapping[str, str], key: str, default: str) -> str:
    value = src.get(key, "")
    return value if value.strip() else default


def _path(src: Mapping[str, str], key: str, default: Path) -> Path:
    value = src.get(key, "").strip()
    return Path(value).expanduser() if value else default


def _duration(src: Mapping[str, str], key: str, default: float) -> float:
    try:
        value = float(src.get(key, ""))
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return min(max(value, _MIN_DURATION_S), _MAX_DURATION_S)


def _name_bytes(src: Mapping[str, str], key: str, default: int) -> int:
    try:
        value = int(src.get(key, "").strip())
    except (TypeError, ValueError):
        return default
    return min(max(value, _MIN_NAME_BYTES), _MAX_NAME_BYTES)


def _valid_image(value: str) -> str:
    text = value.strip()
    if not text or text.startswith("-") or _IMAGE_RE.fullmatch(text) is None:
        return ""
    return text


def _image(src: Mapping[str, str], launch_root: Path) -> str:
    direct = src.get("AGY_DOCKER_IMAGE", "").strip()
    if direct:
        return _valid_image(direct)
    marker = launch_root / "image-id"
    try:
        info = marker.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return ""
        if info.st_uid != os.getuid() or (info.st_mode & 0o022) != 0:
            return ""
        return _valid_image(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return ""


def _extra_deny_roots(src: Mapping[str, str]) -> tuple[tuple[Path, ...], bool]:
    raw = src.get("AGY_DOCKER_EXTRA_DENY_ROOTS_JSON", "").strip()
    if not raw:
        return (), True
    try:
        parsed = cast("object", json.loads(raw))
    except ValueError:
        return (), False
    if not isinstance(parsed, list):
        return (), False
    roots: list[Path] = []
    for item in cast("list[object]", parsed):
        if not isinstance(item, str) or not item.strip():
            return (), False
        text = item.strip()
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
            return (), False
        roots.append(Path(text).expanduser())
    return tuple(roots), True


def _real_home(env: Mapping[str, str]) -> Path:
    override = env.get("AGY_REAL_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    home = env.get("HOME", "").strip()
    if home and not any(marker in home for marker in _SANDBOX_HOME_MARKERS):
        return Path(home).expanduser()
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _launch_paths(src: Mapping[str, str]) -> tuple[Path, Path, Path, Path, Path]:
    home = _real_home(src)
    bridge_root = _path(src, "AGY_BRIDGE_ROOT", home / ".dsh/bridges/agy-bridge")
    launch_root = _path(
        src,
        "AGY_LAUNCH_ROOT",
        _path(src, "AGY_DOCKER_LAUNCH_ROOT", home / ".config/agy-launch"),
    )
    workspace = _path(src, "AGY_WORKSPACE", bridge_root / "workspace")
    sandbox_dir = _path(src, "AGY_DOCKER_SANDBOX", workspace / "sandbox")
    return home, bridge_root, launch_root, workspace, sandbox_dir


def load_docker_config(env: Mapping[str, str] | None = None) -> DockerConfig:
    """Build a DockerConfig from env (or os.environ) with safe defaults."""
    eff_env: Mapping[str, str] = os.environ if env is None else env
    home, bridge_root, launch_root, workspace, sandbox_dir = _launch_paths(eff_env)
    runtime_state = load_runtime_state_config(eff_env, launch_root=launch_root)
    mode_norm = _text(eff_env, "AGY_DOCKER_MODE", "auto").strip().lower()
    deny_roots, deny_valid = _extra_deny_roots(eff_env)
    raw_tmp = eff_env.get("TMPDIR", "").strip()
    tmpdir = Path(raw_tmp).expanduser() if raw_tmp else None
    return DockerConfig(
        bridge_root=bridge_root,
        real_home=home,
        launch_root=launch_root,
        workspace=workspace,
        sandbox_dir=sandbox_dir,
        slots_root=_path(eff_env, "AGY_DOCKER_SLOTS_ROOT", launch_root / "docker-slots"),
        slot_file=_path(eff_env, "AGY_DOCKER_SLOT_FILE", launch_root / "cli-slot"),
        dispatch_log=_path(
            eff_env, "AGY_DOCKER_DISPATCH_LOG", launch_root / "docker-dispatch.log"
        ),
        mode="auto" if mode_norm == "auto" else "off",
        launcher_bin=_path(eff_env, "AGY_DOCKER_LAUNCHER", launch_root / "agy-docker-launcher"),
        host_cli=_path(eff_env, "AGY_HOST_CLI", launch_root / "agy-cli.sh"),
        docker_bin=_text(eff_env, "AGY_DOCKER_BIN", "docker"),
        image=_image(eff_env, launch_root),
        container_home=_text(eff_env, "AGY_DOCKER_CONTAINER_HOME", "/home/agy"),
        extra_deny_roots=deny_roots,
        use_proxy=_text(eff_env, "AGY_LIVE_USE_PROXY", "1") == "1",
        proxy_url=_text(eff_env, "AGY_LIVE_PROXY", "http://host.docker.internal:10820"),
        network=_text(eff_env, "AGY_LIVE_NETWORK", "bridge"),
        tmpfs_size=_text(eff_env, "AGY_DOCKER_TMPFS_SIZE", "64m"),
        cleanup_timeout_s=_duration(eff_env, "AGY_DOCKER_CLEANUP_TIMEOUT_S", 5.0),
        cleanup_retry_interval_s=_duration(eff_env, "AGY_DOCKER_CLEANUP_RETRY_INTERVAL_S", 0.1),
        name_random_bytes=_name_bytes(eff_env, "AGY_DOCKER_NAME_RANDOM_BYTES", 6),
        extra_deny_roots_valid=deny_valid,
        runtime_state=runtime_state,
        require_slot=_text(eff_env, "AGY_DOCKER_REQUIRE_SLOT", "0") == "1",
        ephemeral_state=_text(eff_env, "AGY_DOCKER_EPHEMERAL_STATE", "0") == "1",
        tmpdir=tmpdir,
    )
