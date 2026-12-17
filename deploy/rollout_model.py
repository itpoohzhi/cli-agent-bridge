"""Типы blue/green rollout: профиль сервиса, ошибки и разбор plist поколения."""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import plistlib
import re
from collections.abc import Mapping
from typing import NamedTuple, cast


class RolloutError(RuntimeError):
    """Stop the operation."""


class NotReady(RolloutError):
    """Retry a transient probe failure."""


@dataclass(frozen=True)
class ServiceProfile:
    """Что отличает сервис за proxy: порт, пути записи, токен и pre-drain; hub сохраняет прежний контракт."""

    name: str
    public_port: int
    port_env: str
    state_env: str | None
    workspace_env: str | None
    token_envs: tuple[str, ...]
    release_subpath: str = ""
    required_envs: tuple[str, ...] = ()
    pre_drain_path: str | None = None
    strict: bool = False  # worktree/entrypoint/непересечение путей записи/память до Phase A
    entrypoint_name: str = "start.sh"  # ожидаемая точка входа в `<release>/<release_subpath>`
    root_env: str | None = None  # env plist, который обязан указывать на `<release>/<release_subpath>`


HUB_PROFILE = ServiceProfile("hub", 9882, "BRIDGE_PORT", "BRIDGE_STATE_DIR", None, ("BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY"))
AGY_PROFILE = ServiceProfile(
    "agy", 9887, "AGY_BRIDGE_PORT", None, "AGY_BRIDGE_WORKSPACE", ("AGY_BRIDGE_KEY",),
    release_subpath="bridges/agy-bridge",
    required_envs=("AGY_BRIDGE_WORKSPACE", "AGY_WORKSPACE", "AGY_BRIDGE_ROOT", "AGY_BRIDGE_CLEAN_HOME"),
    pre_drain_path="/v1/drain", strict=True, root_env="AGY_BRIDGE_ROOT",
)
PROFILES: dict[str, ServiceProfile] = {item.name: item for item in (HUB_PROFILE, AGY_PROFILE)}


class Generation(NamedTuple):
    label: str
    port: int
    state: Path
    plist_path: Path
    release: Path
    workspace: Path
    exit_timeout: int
    entrypoint: Path | None = None
    writes: tuple[Path, ...] = ()
    env: tuple[tuple[str, str], ...] = ()


def validate_finite_float(value: object, name: str, *, allow_zero: bool) -> float:
    """Конечное неотрицательное число (не `bool`); `allow_zero=False` запрещает и `0.0`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RolloutError(f"STOP: {name} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0 or (number == 0 and not allow_zero):
        raise RolloutError(f"STOP: {name} must be finite and {'non-negative' if allow_zero else 'positive'}")
    return number


def auth_token(profile: ServiceProfile = HUB_PROFILE, environ: Mapping[str, str] | None = None) -> str:
    source = os.environ if environ is None else environ
    token = next((source[name] for name in profile.token_envs if source.get(name)), "")
    if not token:
        raise RolloutError(" or ".join(profile.token_envs) + " is required")
    return token


def _resolved(raw: str | None) -> Path:
    if not raw:
        raise RolloutError("STOP: missing generation path")
    return Path(raw).resolve()


def generation(path: Path, profile: ServiceProfile = HUB_PROFILE) -> Generation:
    data = cast(dict[str, object], plistlib.loads(path.read_bytes()))
    env, args = cast(dict[str, str], data["EnvironmentVariables"]), cast(list[str], data["ProgramArguments"])
    timeout = data["ExitTimeOut"]
    if type(timeout) is not int or timeout <= 0 or not re.fullmatch(r"[\w.-]+", cast(str, data["Label"])):
        raise RolloutError("STOP: invalid generation label or ExitTimeOut")
    if "BRIDGE_EXIT_TIMEOUT_S" in env and int(env["BRIDGE_EXIT_TIMEOUT_S"]) != timeout:
        raise RolloutError("BRIDGE_EXIT_TIMEOUT_S must match ExitTimeOut")
    if missing := [name for name in profile.required_envs if not env.get(name)]:
        raise RolloutError(f"STOP: generation env is missing {', '.join(missing)}")
    working = _resolved(cast(str, data["WorkingDirectory"]))
    workspace = _resolved(env.get(profile.workspace_env or "")) if profile.workspace_env else working
    state = _resolved(env.get(profile.state_env or "")) if profile.state_env else workspace
    entry = Path(args[1]).resolve()
    release = entry.parents[len(Path(profile.release_subpath).parts)]
    logs = tuple(_resolved(cast(str, data[key])).parent for key in ("StandardOutPath", "StandardErrorPath") if key in data)
    extra = tuple(_resolved(env[name]) for name in ("AGY_WORKSPACE", "AGY_BRIDGE_CLEAN_HOME") if name in env)
    writes = (state, workspace, working, *extra, *logs)
    return Generation(cast(str, data["Label"]), int(env[profile.port_env]), state, path, release, workspace, timeout,
                      entry, writes, tuple(sorted(env.items())))
