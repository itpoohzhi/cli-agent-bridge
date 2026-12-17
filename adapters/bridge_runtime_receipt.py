# pyright: strict
"""Атомарный адаптер записи и чтения runtime-квитанции моста (Phase 1 thin blue/green)."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from core.bridge_config_domain import EffectiveBridgeConfig
from core.bridge_env_schema import BridgeEnvError, BridgeProfileName, is_secret_key

RECEIPT_SCHEMA_VERSION: Final[str] = "bridge-runtime-receipt/1"
MAX_RECEIPT_BYTES: Final[int] = 8192

_TMP_FLAGS: Final[int] = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_READ_FLAGS: Final[int] = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
_RECEIPT_MODE: Final[int] = 0o600
_EXPECTED_KEYS: Final[frozenset[str]] = frozenset({
    "schema_version", "profile", "pid", "managed", "common_env_path",
    "common_env_sha256", "non_secret_snapshot_sha256", "operation_ledger_path",
    "durable_retry_ledger", "non_secret_env",
})


@dataclass(frozen=True)
class RuntimeReceipt:
    """Иммутабельная несекретная runtime-квитанция запущенного процесса моста."""

    profile: BridgeProfileName
    pid: int
    managed: bool
    common_env_path: str | None
    common_env_sha256: str | None
    non_secret_snapshot_sha256: str
    operation_ledger_path: str | None
    durable_retry_ledger: bool
    non_secret_env: dict[str, str]
    schema_version: str = RECEIPT_SCHEMA_VERSION

    def to_payload(self) -> dict[str, object]:
        """Сериализуемое JSON-представление квитанции без секретов."""
        return {
            "schema_version": self.schema_version, "profile": self.profile, "pid": self.pid,
            "managed": self.managed, "common_env_path": self.common_env_path,
            "common_env_sha256": self.common_env_sha256, "non_secret_snapshot_sha256": self.non_secret_snapshot_sha256,
            "operation_ledger_path": self.operation_ledger_path, "durable_retry_ledger": self.durable_retry_ledger,
            "non_secret_env": dict(self.non_secret_env),
        }


def _make_receipt(config: EffectiveBridgeConfig, pid: int, env_map: dict[str, str]) -> tuple[RuntimeReceipt, bytes]:
    rec = RuntimeReceipt(
        profile=config.profile, pid=pid, managed=config.managed, common_env_path=config.common_env_path,
        common_env_sha256=config.common_env_sha256, non_secret_snapshot_sha256=config.non_secret_snapshot_sha256,
        operation_ledger_path=config.operation_ledger_path, durable_retry_ledger=config.durable_retry_ledger,
        non_secret_env=dict(sorted(env_map.items())), schema_version=RECEIPT_SCHEMA_VERSION,
    )
    raw = json.dumps(rec.to_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return rec, raw


def _fit_receipt(config: EffectiveBridgeConfig, *, pid: int) -> tuple[RuntimeReceipt, bytes]:
    """Укладывает квитанцию в `MAX_RECEIPT_BYTES`, отбрасывая наиболее крупные env-значения."""
    env_map = {k: v for k, v in sorted(config.non_secret_snapshot().items()) if not is_secret_key(k)}
    receipt, encoded = _make_receipt(config, pid, env_map)
    if len(encoded) <= MAX_RECEIPT_BYTES:
        return receipt, encoded
    drop_order = sorted(env_map, key=lambda k: (len(k.encode()) + len(env_map[k].encode()), k), reverse=True)
    trimmed = dict(env_map)
    for key in drop_order:
        del trimmed[key]
        receipt, encoded = _make_receipt(config, pid, trimmed)
        if len(encoded) <= MAX_RECEIPT_BYTES:
            return receipt, encoded
    raise BridgeEnvError("RECEIPT_TOO_LARGE", f"receipt exceeds {MAX_RECEIPT_BYTES} bytes ({len(encoded)} B)")


def write_runtime_receipt(path: Path, config: EffectiveBridgeConfig, *, pid: int | None = None) -> RuntimeReceipt:
    """Атомарно записывает несекретную runtime-квитанцию и возвращает `RuntimeReceipt`."""
    effective_pid = os.getpid() if pid is None else pid
    receipt, payload = _fit_receipt(config, pid=effective_pid)
    tmp_path = path.parent / f".{path.name}.{effective_pid}.{secrets.token_hex(8)}.tmp"
    fd: int | None = None
    replaced = False
    try:
        fd = os.open(tmp_path, _TMP_FLAGS, _RECEIPT_MODE)
        os.fchmod(fd, _RECEIPT_MODE)
        written = 0
        while written < len(payload):
            n = os.write(fd, payload[written:])
            if n <= 0:
                raise OSError("short write to runtime receipt")
            written += n
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp_path, path)
        replaced = True
    except OSError as exc:
        raise BridgeEnvError("IO_ERROR", f"failed to write runtime receipt {path}: {exc}") from exc
    finally:
        if fd is not None:
            os.close(fd)
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
    return receipt


def _read_bounded(path: Path) -> bytes:
    fd: int | None = None
    try:
        try:
            fd = os.open(path, _READ_FLAGS)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise BridgeEnvError("FILE_NOT_FOUND", f"runtime receipt not found: {path}") from exc
            if exc.errno == errno.ELOOP:
                raise BridgeEnvError("SYMLINK_FORBIDDEN", f"receipt symlink forbidden: {path}") from exc
            raise BridgeEnvError("IO_ERROR", f"failed to open receipt {path}: {exc}") from exc
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BridgeEnvError("NOT_REGULAR_FILE", f"receipt is not a regular file: {path}")
        if st.st_size > MAX_RECEIPT_BYTES:
            raise BridgeEnvError("RECEIPT_TOO_LARGE", f"receipt size {st.st_size} > {MAX_RECEIPT_BYTES}")
        data = b""
        while len(data) <= MAX_RECEIPT_BYTES:
            chunk = os.read(fd, MAX_RECEIPT_BYTES + 1 - len(data))
            if not chunk:
                return data
            data += chunk
        raise BridgeEnvError("RECEIPT_TOO_LARGE", f"receipt read exceeds {MAX_RECEIPT_BYTES} bytes")
    except OSError as exc:
        raise BridgeEnvError("IO_ERROR", f"failed to read receipt {path}: {exc}") from exc
    finally:
        if fd is not None:
            os.close(fd)


def _opt_str(raw: dict[str, object], key: str) -> str | None:
    val = raw[key]
    if val is not None and not isinstance(val, str):
        raise BridgeEnvError("INVALID_RECEIPT_SCHEMA", f"{key!r} must be str or null")
    return val


def read_runtime_receipt(path: Path) -> RuntimeReceipt:
    """Читает и валидирует runtime-квитанцию (размер `<= MAX_RECEIPT_BYTES` и схема)."""
    data = _read_bounded(path)
    try:
        parsed: object = cast(object, json.loads(data.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BridgeEnvError("INVALID_RECEIPT_JSON", f"invalid receipt JSON in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise BridgeEnvError("INVALID_RECEIPT_SCHEMA", "receipt root must be a JSON object")
    raw = cast(dict[str, object], parsed)
    if frozenset(raw.keys()) != _EXPECTED_KEYS or raw["schema_version"] != RECEIPT_SCHEMA_VERSION:
        raise BridgeEnvError("INVALID_RECEIPT_SCHEMA", "invalid receipt keys or schema_version")
    profile = raw["profile"]
    if profile not in ("hub", "agy"):
        raise BridgeEnvError("INVALID_RECEIPT_SCHEMA", f"invalid profile: {profile!r}")
    pid = raw["pid"]
    if not isinstance(pid, int) or isinstance(pid, bool) or pid < 0:
        raise BridgeEnvError("INVALID_RECEIPT_SCHEMA", f"invalid pid: {pid!r}")
    managed, durable = raw["managed"], raw["durable_retry_ledger"]
    snapshot_sha, raw_env = raw["non_secret_snapshot_sha256"], raw["non_secret_env"]
    if not isinstance(managed, bool) or not isinstance(durable, bool):
        raise BridgeEnvError("INVALID_RECEIPT_SCHEMA", "managed and durable_retry_ledger must be bool")
    if not isinstance(snapshot_sha, str) or not snapshot_sha or not isinstance(raw_env, dict):
        raise BridgeEnvError("INVALID_RECEIPT_SCHEMA", "invalid snapshot hash or non_secret_env")
    env_out: dict[str, str] = {}
    for k, v in cast(dict[object, object], raw_env).items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise BridgeEnvError("INVALID_RECEIPT_SCHEMA", "non_secret_env entries must be str -> str")
        if is_secret_key(k):
            raise BridgeEnvError("SECRET_KEY_FORBIDDEN", f"secret key forbidden in receipt: {k!r}")
        env_out[k] = v
    return RuntimeReceipt(
        profile=profile, pid=pid, managed=managed, common_env_path=_opt_str(raw, "common_env_path"),
        common_env_sha256=_opt_str(raw, "common_env_sha256"), non_secret_snapshot_sha256=snapshot_sha,
        operation_ledger_path=_opt_str(raw, "operation_ledger_path"), durable_retry_ledger=durable,
        non_secret_env=env_out, schema_version=RECEIPT_SCHEMA_VERSION,
    )
