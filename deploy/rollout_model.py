"""Типы blue/green rollout: профиль сервиса, ошибки и разбор plist поколения."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import os
from pathlib import Path
import plistlib
import re
import sys
from typing import NamedTuple, NoReturn, cast

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters.bridge_env_io import (  # noqa: E402
    BridgeEnvIOError,
    load_effective_bridge_config,
    read_secure_common_env_bytes,
)
from core.bridge_config_domain import EffectiveBridgeConfig  # noqa: E402
from core.bridge_env_schema import BridgeEnvError, BridgeProfileName, validate_quarantine_v2_binding  # noqa: E402
from core.env_hot_reload import parse_env_text, resolve_env_file_path  # noqa: E402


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
    deprecated: bool = False  # deprecated на rollback-окно переходного периода single-bridge


HUB_PROFILE = ServiceProfile("hub", 9882, "BRIDGE_PORT", "BRIDGE_STATE_DIR", None, ("BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY"))
AGY_PROFILE = ServiceProfile(
    "agy", 9887, "AGY_BRIDGE_PORT", None, "AGY_BRIDGE_WORKSPACE", ("AGY_BRIDGE_KEY",),
    release_subpath="bridges/agy-bridge",
    required_envs=("AGY_BRIDGE_WORKSPACE", "AGY_WORKSPACE", "AGY_BRIDGE_ROOT", "AGY_BRIDGE_CLEAN_HOME"),
    pre_drain_path="/v1/drain", strict=True, root_env="AGY_BRIDGE_ROOT", deprecated=True,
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
    effective: EffectiveBridgeConfig | None = None
    quota_cache_path: Path | None = None
    sq_checkpoint_path: Path | None = None


def validate_finite_float(value: object, name: str, *, allow_zero: bool) -> float:
    """Конечное неотрицательное число (не `bool`); `allow_zero=False` запрещает и `0.0`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RolloutError(f"STOP: {name} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0 or (number == 0 and not allow_zero):
        raise RolloutError(f"STOP: {name} must be finite and {'non-negative' if allow_zero else 'positive'}")
    return number


def _validate_header_token(value: str) -> tuple[str | None, str | None]:
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        return None, "invalid_token_control_char"
    if not value.strip():
        return None, None
    return value, None


def _extract_token_or_reason(
    source: Mapping[str, object],
    token_envs: tuple[str, ...],
) -> tuple[str | None, str | None]:
    for name in token_envs:
        if name not in source:
            continue
        raw = source[name]
        if not isinstance(raw, str):
            continue
        token, reason = _validate_header_token(raw)
        if token is not None or reason is not None:
            return token, reason
    return None, None


def _resolve_dotenv_token(token_envs: tuple[str, ...]) -> tuple[str | None, str | None]:
    try:
        path = resolve_env_file_path()
        raw_bytes, _, _ = read_secure_common_env_bytes(path)
        text = raw_bytes.decode("utf-8")
        parsed = parse_env_text(text)
    except BridgeEnvIOError as exc:
        if exc.code == "FILE_NOT_FOUND":
            return None, None
        return None, f"bridge_env_io_error:{exc.code}"
    except UnicodeDecodeError:
        return None, "invalid_utf8"
    return _extract_token_or_reason(parsed, token_envs)


def _resolve_auth_token_or_reason(
    profile: ServiceProfile,
    environ: Mapping[str, str] | None,
) -> tuple[str | None, str | None]:
    if environ is not None:
        return _extract_token_or_reason(environ, profile.token_envs)
    token, reason = _extract_token_or_reason(os.environ, profile.token_envs)
    if token is None and reason is None:
        return _resolve_dotenv_token(profile.token_envs)
    return token, reason


def _raise_clean_rollout_error(message: str) -> NoReturn:
    """Поднять `RolloutError` без ссылок на активное исключение вызывающей стороны."""
    try:
        raise RolloutError(message)
    except RolloutError as err:
        err.__cause__ = None
        err.__context__ = None
        err.__suppress_context__ = True
        raise


def auth_token(profile: ServiceProfile = HUB_PROFILE, environ: Mapping[str, str] | None = None) -> str:
    try:
        token, reason = _resolve_auth_token_or_reason(profile, environ)
    finally:
        environ = None  # traceback кадра не должен удерживать mapping с секретами
    if token is not None:
        return token
    msg = " or ".join(profile.token_envs) + " is required"
    _raise_clean_rollout_error(msg if reason is None else f"{msg} ({reason})")


def _resolved(raw: str | None) -> Path:
    if not raw:
        raise RolloutError("STOP: missing generation path")
    return Path(raw).resolve()


def _generation_env(
    profile: ServiceProfile, raw_env: Mapping[str, str],
) -> tuple[Mapping[str, str], EffectiveBridgeConfig | None]:
    effective: EffectiveBridgeConfig | None = None
    env = raw_env
    try:
        if "BRIDGE_COMMON_ENV_FILE" in raw_env:
            effective = load_effective_bridge_config(
                profile=cast(BridgeProfileName, profile.name),
                generation_env=raw_env,
            )
            env = effective.env_dict()
        validate_quarantine_v2_binding(env)
    except BridgeEnvError as exc:
        raise RolloutError(f"STOP: {exc}") from None
    return env, effective


def _sq_path(env: Mapping[str, str], key: str) -> Path | None:
    if key not in env:
        return None
    raw = env[key]
    if not Path(raw).is_absolute():
        raise RolloutError(f"STOP: {key} must be an absolute path")
    return _resolved(raw)


def generation(path: Path, profile: ServiceProfile = HUB_PROFILE) -> Generation:
    data = cast(dict[str, object], plistlib.loads(path.read_bytes()))
    raw_env = cast(dict[str, str], data["EnvironmentVariables"])
    if profile.name == "agy" and not str(raw_env.get("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", "")).strip():
        raise RolloutError("STOP: agy generation plist is missing AGY_BRIDGE_DYNAMIC_CONFIG_PATH")
    args = cast(list[str], data["ProgramArguments"])
    timeout = data["ExitTimeOut"]
    if type(timeout) is not int or timeout <= 0 or not re.fullmatch(r"[\w.-]+", cast(str, data["Label"])):
        raise RolloutError("STOP: invalid generation label or ExitTimeOut")
    env, effective = _generation_env(profile, raw_env)
    if "BRIDGE_EXIT_TIMEOUT_S" in env and int(env["BRIDGE_EXIT_TIMEOUT_S"]) != timeout:
        raise RolloutError("BRIDGE_EXIT_TIMEOUT_S must match ExitTimeOut")
    if missing := [name for name in profile.required_envs if not env.get(name)]:
        raise RolloutError(f"STOP: generation env is missing {', '.join(missing)}")
    working = _resolved(cast(str, data["WorkingDirectory"]))
    if profile.workspace_env:
        workspace = _resolved(env.get(profile.workspace_env))
    elif env.get("BRIDGE_WORKSPACE"):
        workspace = _resolved(env["BRIDGE_WORKSPACE"])
    else:
        workspace = working
    state = _resolved(env.get(profile.state_env)) if profile.state_env else workspace
    entry = Path(args[1]).resolve()
    release = entry.parents[len(Path(profile.release_subpath).parts)]
    logs = tuple(_resolved(cast(str, data[key])).parent for key in ("StandardOutPath", "StandardErrorPath") if key in data)
    extra = [_resolved(env[name]) for name in ("AGY_WORKSPACE", "AGY_BRIDGE_CLEAN_HOME") if env.get(name)]
    if effective is not None and raw_env.get("BRIDGE_DYNAMIC_CONFIG_PATH"):
        extra.append(_resolved(raw_env["BRIDGE_DYNAMIC_CONFIG_PATH"]))
    quota_cache_path = _sq_path(env, "BRIDGE_QUOTA_CACHE_PATH")
    sq_checkpoint_path = _sq_path(env, "BRIDGE_SQ_CHECKPOINT_PATH")
    for storage_path in (quota_cache_path, sq_checkpoint_path):
        if storage_path is not None:
            extra.extend((storage_path.parent, storage_path))
    writes = (state, workspace, working, *extra, *logs)
    return Generation(
        cast(str, data["Label"]), int(env[profile.port_env]), state, path, release,
        workspace, timeout, entry, writes, tuple(sorted(env.items())), effective,
        quota_cache_path=quota_cache_path, sq_checkpoint_path=sq_checkpoint_path,
    )
