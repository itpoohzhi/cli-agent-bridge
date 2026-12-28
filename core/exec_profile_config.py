"""Операторские гранты: синхронная сверка и закрытый отказ без старых прав."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Final, cast

from core.exec_profile_types import ALLOWED_EXEC_PROFILES, ExecConfigSnapshot, ExecGrant
from core.zero_canon_fs import read_gigarc_bool, resolve_hub_dynamic_config

FLAG_EXEC_SERVER_LOOP: Final[str] = "BRIDGE_EXEC_SERVER_LOOP_ENABLED"
FLAG_EXEC_CODER_UNRESTRICTED: Final[str] = "BRIDGE_EXEC_CODER_UNRESTRICTED_ENABLED"
FLAG_EXEC_CLI_SERVER_LOOP: Final[str] = "BRIDGE_EXEC_CLI_SERVER_LOOP_ENABLED"
KEY_EXEC_CLI_TRANSPORTS: Final[str] = "exec_profile_cli_transports"
_ALLOWED_CLI_TRANSPORTS: Final[frozenset[str]] = frozenset(
    {"agy-stream-json", "msp-v1", "opencode-acp", "qoder-acp"}
)
_DEFAULT_CLI_CODER_MAX_SLOTS: Final[int] = 20
_DEFAULT_CLI_RSS_WATERMARK_BYTES: Final[int] = 512 * 1024 * 1024

DEFAULT_SENSITIVE_ROOTS: Final = (
    "~/.dsh", "~/.ssh", "~/.gnupg", "~/.claude", "~/.codex", "~/.config/cli-agent-bridge",
)
_LIMITS: Final = (
    ("config_max_bytes", 1048576), ("max_grants", 4096), ("max_active_leases", 40),
    ("max_cwd_waiters", 40), ("cwd_wait_timeout_s", 30.0), ("safety_cap_s", 3600.0),
)


def is_server_loop_enabled(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return read_gigarc_bool(FLAG_EXEC_SERVER_LOOP, resolve_hub_dynamic_config(env), environ=env, default=False)

def is_coder_unrestricted_enabled(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return read_gigarc_bool(FLAG_EXEC_CODER_UNRESTRICTED, resolve_hub_dynamic_config(env), environ=env, default=False)

def is_cli_server_loop_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Читает флаг допуска CLI server-loop (по умолчанию выключен, fail-closed)."""
    env = os.environ if environ is None else environ
    return read_gigarc_bool(FLAG_EXEC_CLI_SERVER_LOOP, resolve_hub_dynamic_config(env), environ=env, default=False)


def _cli_transports(value: object) -> tuple[str, ...]:
    """Валидирует список допущенных CLI-транспортов; неизвестные отклоняет."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("invalid_cli_transports")
    result: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str) or item not in _ALLOWED_CLI_TRANSPORTS:
            raise ValueError("invalid_cli_transports")
        if item not in result:
            result.append(item)
    return tuple(result)


def read_cli_server_loop_transports(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Читает пересечение белых списков dynamic_config и env (fail-closed)."""
    env = os.environ if environ is None else environ
    raw_env = env.get("BRIDGE_EXEC_CLI_TRANSPORTS")
    try:
        path = resolve_hub_dynamic_config(env)
        data = cast(object, json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else {}
        file_list = _cli_transports(cast(Mapping[str, object], data).get(KEY_EXEC_CLI_TRANSPORTS)) if isinstance(data, dict) else ()
        if raw_env is None:
            return file_list
        env_list = _cli_transports([p.strip() for p in raw_env.split(",") if p.strip()])
        return tuple(t for t in file_list if t in env_list)
    except (OSError, ValueError, TypeError):
        return ()


def resolve_effective_cli_server_loop(
    snap: ExecConfigSnapshot | None, environ: Mapping[str, str] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed AND-композиция: выключение в любом источнике закрывает CLI server-loop."""
    if snap is None or not snap.enabled or not snap.valid or not snap.cli_server_loop_enabled or not is_cli_server_loop_enabled(environ):
        return False, ()
    dyn = read_cli_server_loop_transports(environ)
    allowed = tuple(t for t in snap.cli_server_loop_transports if t in dyn)
    return (True, allowed) if allowed else (False, ())


def _positive_int(config: Mapping[str, object], key: str, default: int) -> int:
    raw = config.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError(f"invalid_{key}")
    return raw


def hash_bearer_key(token: str) -> str:
    """Вычисляет индекс ключа, не сохраняя исходный bearer."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in cast(dict[object, object], value)):
        raise ValueError("invalid_config")
    return cast(Mapping[str, object], value)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_keys")
        result[key] = value
    return result


def _paths(value: object, *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError("invalid_roots")
    paths: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str) or not item or "\0" in item or not os.path.isabs(item):
            raise ValueError("invalid_roots")
        paths.append(item)
    return tuple(paths)


def _grants(value: object, maximum: int) -> dict[str, ExecGrant]:
    entries = _mapping(value)
    if len(entries) > maximum:
        raise ValueError("too_many_grants")
    result: dict[str, ExecGrant] = {}
    for key, entry in entries.items():
        if re.fullmatch(r"[0-9a-f]{64}", key) is None:
            raise ValueError("invalid_grant")
        grant = _mapping(entry)
        profiles = grant.get("allowed_profiles")
        if not isinstance(profiles, list) or not profiles:
            raise ValueError("invalid_profiles")
        if any(not isinstance(p, str) or p not in ALLOWED_EXEC_PROFILES for p in cast(list[object], profiles)):
            raise ValueError("invalid_profiles")
        grant_id = grant.get("grant_id")
        if not isinstance(grant_id, str) or not grant_id.strip():
            raise ValueError("invalid_grant")
        result[key] = ExecGrant(grant_id, frozenset(cast(list[str], profiles)),
                                _paths(grant.get("allowed_cwd_roots", [])))
    return result


def _limits(config: Mapping[str, object], env: Mapping[str, str]) -> tuple[int | float, ...]:
    values: list[int | float] = []
    for name, default in _LIMITS:
        raw = env.get("BRIDGE_EXEC_" + name.upper(), config.get(name, default))
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise ValueError("invalid_limits")
        number = float(raw)
        if not math.isfinite(number) or number <= 0:
            raise ValueError("invalid_limits")
        if isinstance(default, int) and not number.is_integer():
            raise ValueError("invalid_limits")
        values.append(int(number) if isinstance(default, int) else number)
    return tuple(values)


def _trusted(info: os.stat_result) -> None:
    if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
        raise ValueError("untrusted_config")


def _open_parent(path: Path, check: bool) -> int:
    """Фиксирует проверенную цепочку родителя дескрипторами каталогов."""
    parent = Path(os.path.realpath(path.parent))
    fd = os.open(parent.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if check:
            _trusted(os.fstat(fd))
        for part in parent.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            if check:
                _trusted(os.fstat(fd))
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_config(path: Path, maximum: int, check: bool) -> bytes:
    parent_fd = _open_parent(path, check)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        try:
            info = os.fstat(fd)
            _trusted(info)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("invalid_config_file")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                raw = handle.read(maximum + 1)
            if len(raw) > maximum:
                raise ValueError("config_too_large")
            return raw
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


class ExecProfileConfigStore:
    """Единственный владелец снимка и сериализованного reload в процессе."""

    def __init__(self, *, trusted_parent_check: bool = True) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._snapshot: ExecConfigSnapshot | None = None
        self._content_sha256: str = ""
        self._generation: int = 0
        self._trusted_parent_check: bool = trusted_parent_check
        self._settings: tuple[str | None, ...] = ()

    def is_enabled(self, environ: Mapping[str, str] | None = None) -> bool:
        env = os.environ if environ is None else environ
        if env.get("BRIDGE_EXEC_PROFILES_ENABLED", "0").strip().lower() not in (
            "1", "true", "yes", "on",
        ):
            return False
        return read_gigarc_bool("BRIDGE_EXEC_PROFILES_ENABLED", resolve_hub_dynamic_config(env),
                                environ=env, default=False)

    def _invalid(self, enabled: bool, error: str) -> ExecConfigSnapshot:
        return ExecConfigSnapshot(enabled, False, self._generation, "", {},
                                  tuple(str(Path.home() / p[2:]) for p in DEFAULT_SENSITIVE_ROOTS),
                                  error=error)

    def load_snapshot(self, *, force_elevated_check: bool = True,
                      environ: Mapping[str, str] | None = None) -> ExecConfigSnapshot:
        if not force_elevated_check or not self.is_enabled(environ):
            return self._invalid(False, "disabled")
        env = dict(os.environ if environ is None else environ)
        with self._lock:
            try:
                limits = _limits({}, env)
                path = Path(env["BRIDGE_EXEC_PROFILES_PATH"])
                if not path.is_absolute():
                    raise ValueError("invalid_config_path")
                raw = _read_config(path, int(limits[0]), self._trusted_parent_check)
                digest = hashlib.sha256(raw).hexdigest()
                settings = tuple(env.get("BRIDGE_EXEC_" + name.upper()) for name, _ in _LIMITS)
                if (self._snapshot is not None and self._snapshot.valid
                        and self._content_sha256 == digest and self._settings == settings):
                    return self._snapshot
                snapshot = self._parse(raw, digest, env)
                self._generation = snapshot.generation
                self._snapshot, self._content_sha256, self._settings = snapshot, digest, settings
            except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
                self._generation += 1
                self._content_sha256 = ""
                self._snapshot = self._invalid(True, "invalid_exec_config")
            return self._snapshot

    def _parse(self, raw: bytes, digest: str, env: Mapping[str, str]) -> ExecConfigSnapshot:
        config = _mapping(cast(object, json.loads(raw, object_pairs_hook=_unique_pairs)))
        if config.get("schema_version") != "1.0":
            raise ValueError("invalid_schema")
        limits = _limits(config, env)
        if len(raw) > limits[0]:
            raise ValueError("config_too_large")
        roots = (tuple(str(Path.home() / p[2:]) for p in DEFAULT_SENSITIVE_ROOTS)
                 if "sensitive_roots" not in config else _paths(config["sensitive_roots"], nonempty=True))
        cwd = config.get("default_cwd")
        if cwd is not None:
            cwd = _paths([cwd], nonempty=True)[0]
        cli_on_raw = config.get("cli_server_loop_enabled", False)
        if not isinstance(cli_on_raw, bool):
            raise ValueError("invalid_cli_server_loop_enabled")
        cli_transports = _cli_transports(config.get(KEY_EXEC_CLI_TRANSPORTS, []))
        cli_max_slots = _positive_int(config, "cli_coder_max_slots", _DEFAULT_CLI_CODER_MAX_SLOTS)
        cli_rss = _positive_int(config, "cli_rss_watermark_bytes", _DEFAULT_CLI_RSS_WATERMARK_BYTES)
        return ExecConfigSnapshot(
            enabled=True, valid=True, generation=self._generation + 1, content_sha256=digest,
            grants=_grants(config.get("grants"), int(limits[1])), sensitive_roots=roots,
            default_cwd=cwd, max_active_leases=int(limits[2]), max_cwd_waiters=int(limits[3]),
            cwd_wait_timeout_s=float(limits[4]), safety_cap_s=float(limits[5]),
            cli_server_loop_enabled=cli_on_raw,
            cli_server_loop_transports=cli_transports,
            cli_coder_max_slots=cli_max_slots,
            cli_rss_watermark_bytes=cli_rss,
        )

    def lookup_grant(self, snapshot: ExecConfigSnapshot,
                     bearer_token: str) -> tuple[str | None, ExecGrant | None]:
        if not snapshot.enabled or not snapshot.valid:
            return None, None
        grant = snapshot.grants.get(hash_bearer_key(bearer_token))
        return (None, None) if grant is None else (f"grant:{grant.grant_id}", grant)
