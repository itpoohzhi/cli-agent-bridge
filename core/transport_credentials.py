"""Единая живая граница credentials для readiness и непосредственного send."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping

from core.env_hot_reload import get_hot_env_value
from core.passthrough_pool_lease import pool_credential_ready
from core.transport_settings import TransportSettings

_CREDENTIAL_FIELDS = ("_leased_credential", "api_key_ref", "api_key_env", "api_key")


class CredentialError(RuntimeError):
    """Credential validation failed without exposing its value."""


def _validated_credential(value: object, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit:
        return ""
    key = value.strip()
    if not key or any(not 33 <= ord(char) <= 126 for char in key):
        return ""
    return key


def _validate_credential(value: str, source: str) -> str:
    key = _validated_credential(value, len(value))
    if not key:
        raise CredentialError(f"{source}_credential_invalid")
    return key


def _environment_key(name: object, env: Mapping[str, str]) -> str:
    if not isinstance(name, str):
        return ""
    if not name.isascii() or not name.isidentifier():
        return ""
    if env is os.environ:
        return get_hot_env_value(name)
    return env.get(name, "")


def _file_key(path: str, limit: int) -> str:
    """Читает ограниченный обычный файл; FIFO не может заблокировать open."""
    try:
        descriptor = os.open(os.path.expanduser(path), os.O_RDONLY | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return ""
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                value = handle.read(limit + 1)
        finally:
            os.close(descriptor)
        if len(value) > limit:
            return ""
        return value.decode("utf-8")
    except (OSError, ValueError):
        return ""


def _reference_key(reference: object, env: Mapping[str, str], limit: int) -> str:
    if not isinstance(reference, str):
        return ""
    scheme, separator, target = reference.partition(":")
    if not separator or not target:
        return ""
    if scheme == "env":
        return _environment_key(target, env)
    if scheme == "file":
        return _file_key(target, limit)
    return ""


def resolve_credential(
    config: Mapping[str, object],
    env: Mapping[str, str] | None = None,
    settings: TransportSettings | None = None,
) -> str:
    """Разрешает lease → ref → env → literal без кэша."""
    leased = config.get("_leased_credential")
    limits = settings if settings is not None else TransportSettings.from_env(env)
    if isinstance(leased, str) and leased.strip():
        if len(leased) > limits.credential_max_bytes:
            raise CredentialError("pool_lease_credential_invalid")
        return _validate_credential(leased, "pool_lease")
    source = os.environ if env is None else env
    if config.get("api_key_ref") not in (None, ""):
        value = _reference_key(
            config["api_key_ref"], source, limits.credential_max_bytes
        )
    elif config.get("api_key_env") not in (None, ""):
        value = _environment_key(config["api_key_env"], source)
    else:
        value = config.get("api_key", "")
    return _validated_credential(value, limits.credential_max_bytes)


def credential_required(config: Mapping[str, object]) -> bool:
    """Отличает явный credential от разрешённого локального anonymous upstream."""
    return any(config.get(name) not in (None, "") for name in _CREDENTIAL_FIELDS)


def credential_ready(
    config: Mapping[str, object],
    env: Mapping[str, str] | None = None,
    settings: TransportSettings | None = None,
) -> bool:
    """Проверяет текущий источник, учитывая возможность получить pool lease."""
    if not credential_required(config):
        return True
    try:
        ready = bool(resolve_credential(config, env, settings))
    except CredentialError:
        ready = False
    return ready or pool_credential_ready(config)
