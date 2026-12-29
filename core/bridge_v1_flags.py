"""AGY-scoped bridge kill switches and bounded settings."""

from __future__ import annotations

import json
import math
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn, cast

from core.agy_flag_config import AgyConfigOrigin, resolve_agy_bool_flag, select_agy_config_path
from core.agy_snapshot_limits import snapshot_read_limits, snapshot_size_error
from core.stdio_resident.resident_accel_policy import COMPACT_DIGEST_CLEANUP_ENABLED_FLAG
from core.turn_outcome_contract import (
    DEFAULT_REDACTED_TAIL_MAX_BYTES,
    MAX_REDACTED_TAIL_BYTES,
    MIN_REDACTED_TAIL_BYTES,
    IsolationMode,
)

__all__ = [
    "OBSERVE_ENABLED_FLAG", "TOOL_CALL_VERIFIER_ENABLED_FLAG",
    "ISOLATION_BOUNDARY_ENABLED_FLAG", "ISOLATION_MODE_FLAG",
    "ALLOW_EMULATE_IMAGES_FLAG", "NATIVE_EVENT_AUDIT_ENABLED_FLAG",
    "STANDBY_LEASE_ENABLED_FLAG", "RESIDENT_REASONS_ENABLED_FLAG",
    "COMPACT_DIGEST_CLEANUP_ENABLED_FLAG", "REDACTED_TAIL_ENABLED_FLAG",
    "VERIFIER_MAX_CHARS_KEY", "VERIFIER_MAX_BYTES_KEY", "REDACTED_TAIL_MAX_BYTES_KEY",
    "STANDBY_LEASE_TTL_S_KEY", "LOAD_METRICS_RING_SIZE_KEY",
    "DEFAULT_VERIFIER_MAX_CHARS", "MIN_VERIFIER_MAX_CHARS", "MAX_VERIFIER_MAX_CHARS",
    "DEFAULT_VERIFIER_MAX_BYTES", "MIN_VERIFIER_MAX_BYTES", "MAX_VERIFIER_MAX_BYTES",
    "DEFAULT_REDACTED_TAIL_MAX_BYTES", "MIN_REDACTED_TAIL_MAX_BYTES", "MAX_REDACTED_TAIL_MAX_BYTES",
    "DEFAULT_STANDBY_LEASE_TTL_S", "MIN_STANDBY_LEASE_TTL_S", "MAX_STANDBY_LEASE_TTL_S",
    "DEFAULT_LOAD_METRICS_RING_SIZE", "MIN_LOAD_METRICS_RING_SIZE", "MAX_LOAD_METRICS_RING_SIZE",
    "BridgeV1Flags", "resolve_bridge_v1_flags", "load_bridge_v1_flags",
]

OBSERVE_ENABLED_FLAG: Final = "BRIDGE_V1_OBSERVE_ENABLED"
TOOL_CALL_VERIFIER_ENABLED_FLAG: Final = "BRIDGE_TOOL_CALL_VERIFIER_ENABLED"
ISOLATION_BOUNDARY_ENABLED_FLAG: Final = "BRIDGE_V1_ISOLATION_BOUNDARY_ENABLED"
ISOLATION_MODE_FLAG: Final = "BRIDGE_V1_ISOLATION_MODE"
ALLOW_EMULATE_IMAGES_FLAG: Final = "BRIDGE_V1_ALLOW_EMULATE_IMAGES"
NATIVE_EVENT_AUDIT_ENABLED_FLAG: Final = "BRIDGE_V1_NATIVE_EVENT_AUDIT_ENABLED"
STANDBY_LEASE_ENABLED_FLAG: Final = "BRIDGE_STANDBY_LEASE_ENABLED"
RESIDENT_REASONS_ENABLED_FLAG: Final = "BRIDGE_V1_RESIDENT_REASONS_ENABLED"
REDACTED_TAIL_ENABLED_FLAG: Final = "BRIDGE_V1_REDACTED_TAIL_ENABLED"

VERIFIER_MAX_CHARS_KEY: Final = "BRIDGE_TOOL_CALL_VERIFIER_MAX_CHARS"
VERIFIER_MAX_BYTES_KEY: Final = "BRIDGE_TOOL_CALL_VERIFIER_MAX_BYTES"
REDACTED_TAIL_MAX_BYTES_KEY: Final = "BRIDGE_REDACTED_TAIL_MAX_BYTES"
STANDBY_LEASE_TTL_S_KEY: Final = "BRIDGE_STANDBY_LEASE_TTL_S"
LOAD_METRICS_RING_SIZE_KEY: Final = "BRIDGE_LOAD_METRICS_RING_SIZE"

DEFAULT_VERIFIER_MAX_CHARS: Final = 262_144
MIN_VERIFIER_MAX_CHARS: Final = 1_024
MAX_VERIFIER_MAX_CHARS: Final = 1_048_576
DEFAULT_VERIFIER_MAX_BYTES: Final = 393_216
MIN_VERIFIER_MAX_BYTES: Final = 1_024
MAX_VERIFIER_MAX_BYTES: Final = 2_097_152
MIN_REDACTED_TAIL_MAX_BYTES: Final = MIN_REDACTED_TAIL_BYTES
MAX_REDACTED_TAIL_MAX_BYTES: Final = MAX_REDACTED_TAIL_BYTES
DEFAULT_STANDBY_LEASE_TTL_S: Final = 300.0
MIN_STANDBY_LEASE_TTL_S: Final = 5.0
MAX_STANDBY_LEASE_TTL_S: Final = 3_600.0
DEFAULT_LOAD_METRICS_RING_SIZE: Final = 512
MIN_LOAD_METRICS_RING_SIZE: Final = 16
MAX_LOAD_METRICS_RING_SIZE: Final = 8_192


@dataclass(frozen=True, slots=True)
class BridgeV1Flags:
    observe_enabled: bool = False
    tool_call_verifier_enabled: bool = False
    isolation_boundary_enabled: bool = False
    allow_emulate_images: bool = False
    native_event_audit_enabled: bool = False
    standby_lease_enabled: bool = False
    resident_reasons_enabled: bool = False
    compact_digest_cleanup_enabled: bool = False
    redacted_tail_enabled: bool = False
    isolation_mode: IsolationMode = "off"
    verifier_max_chars: int = DEFAULT_VERIFIER_MAX_CHARS
    verifier_max_bytes: int = DEFAULT_VERIFIER_MAX_BYTES
    redacted_tail_max_bytes: int = DEFAULT_REDACTED_TAIL_MAX_BYTES
    standby_lease_ttl_s: float = DEFAULT_STANDBY_LEASE_TTL_S
    load_metrics_ring_size: int = DEFAULT_LOAD_METRICS_RING_SIZE
    sources: tuple[tuple[str, str], ...] = ()
    selected_path: str | None = None
    corrupt: bool = False

    def is_any_enabled(self) -> bool:
        return any((
            self.observe_enabled, self.tool_call_verifier_enabled,
            self.isolation_boundary_enabled, self.allow_emulate_images,
            self.native_event_audit_enabled, self.standby_lease_enabled,
            self.resident_reasons_enabled, self.compact_digest_cleanup_enabled,
            self.redacted_tail_enabled,
        ))


def _parse_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        parsed = float(value)
    except (ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


class _FlagInputs:
    def __init__(
        self, snapshot: Mapping[str, object] | None, env: Mapping[str, str], origin: AgyConfigOrigin
    ) -> None:
        self.snapshot = snapshot
        self.env = env
        self.origin = origin
        self.sources: list[tuple[str, str]] = []

    def _raw(self, key: str, default: object = None) -> tuple[object, str]:
        if self.snapshot is not None and key in self.snapshot:
            return self.snapshot[key], "snapshot"
        if key in self.env:
            return self.env[key], "env"
        return default, "default"

    def read_bool(self, key: str) -> bool:
        result = resolve_agy_bool_flag(
            key, default=False, env=self.env, snapshot=self.snapshot, origin=self.origin
        )
        self.sources.append((key, result.source))
        return result.value

    def read_mode(self) -> IsolationMode | None:
        raw, source = self._raw(ISOLATION_MODE_FLAG, "off")
        if not isinstance(raw, str) or raw not in ("off", "audit", "enforce"):
            return None
        self.sources.append((ISOLATION_MODE_FLAG, source))
        return cast(IsolationMode, raw)

    def read_int(self, key: str, default: int, minimum: int, maximum: int) -> int:
        raw, source = self._raw(key)
        value = _parse_int(raw)
        if value is None:
            self.sources.append((key, "default"))
            return default
        self.sources.append((key, source))
        return min(maximum, max(minimum, value))

    def read_ttl(self) -> float:
        raw, source = self._raw(STANDBY_LEASE_TTL_S_KEY)
        value = _parse_float(raw)
        if value is None:
            self.sources.append((STANDBY_LEASE_TTL_S_KEY, "default"))
            return DEFAULT_STANDBY_LEASE_TTL_S
        self.sources.append((STANDBY_LEASE_TTL_S_KEY, source))
        return min(MAX_STANDBY_LEASE_TTL_S, max(MIN_STANDBY_LEASE_TTL_S, value))


def resolve_bridge_v1_flags(
    snapshot: Mapping[str, object] | None, env: Mapping[str, str], *,
    origin: AgyConfigOrigin | None = None, corrupt: bool = False,
) -> BridgeV1Flags:
    if corrupt:
        return BridgeV1Flags(corrupt=True)
    inputs = _FlagInputs(snapshot, env, origin if origin is not None else AgyConfigOrigin())
    mode = inputs.read_mode()
    if mode is None:
        return BridgeV1Flags(corrupt=True)
    return BridgeV1Flags(
        observe_enabled=inputs.read_bool(OBSERVE_ENABLED_FLAG),
        tool_call_verifier_enabled=inputs.read_bool(TOOL_CALL_VERIFIER_ENABLED_FLAG),
        isolation_boundary_enabled=inputs.read_bool(ISOLATION_BOUNDARY_ENABLED_FLAG),
        allow_emulate_images=inputs.read_bool(ALLOW_EMULATE_IMAGES_FLAG),
        native_event_audit_enabled=inputs.read_bool(NATIVE_EVENT_AUDIT_ENABLED_FLAG),
        standby_lease_enabled=inputs.read_bool(STANDBY_LEASE_ENABLED_FLAG),
        resident_reasons_enabled=inputs.read_bool(RESIDENT_REASONS_ENABLED_FLAG),
        compact_digest_cleanup_enabled=inputs.read_bool(COMPACT_DIGEST_CLEANUP_ENABLED_FLAG),
        redacted_tail_enabled=inputs.read_bool(REDACTED_TAIL_ENABLED_FLAG),
        isolation_mode=mode,
        verifier_max_chars=inputs.read_int(
            VERIFIER_MAX_CHARS_KEY, DEFAULT_VERIFIER_MAX_CHARS, MIN_VERIFIER_MAX_CHARS, MAX_VERIFIER_MAX_CHARS
        ),
        verifier_max_bytes=inputs.read_int(
            VERIFIER_MAX_BYTES_KEY, DEFAULT_VERIFIER_MAX_BYTES, MIN_VERIFIER_MAX_BYTES, MAX_VERIFIER_MAX_BYTES
        ),
        redacted_tail_max_bytes=inputs.read_int(
            REDACTED_TAIL_MAX_BYTES_KEY, DEFAULT_REDACTED_TAIL_MAX_BYTES,
            MIN_REDACTED_TAIL_MAX_BYTES, MAX_REDACTED_TAIL_MAX_BYTES,
        ),
        standby_lease_ttl_s=inputs.read_ttl(),
        load_metrics_ring_size=inputs.read_int(
            LOAD_METRICS_RING_SIZE_KEY, DEFAULT_LOAD_METRICS_RING_SIZE,
            MIN_LOAD_METRICS_RING_SIZE, MAX_LOAD_METRICS_RING_SIZE,
        ),
        sources=tuple(inputs.sources),
        selected_path=inputs.origin.selected_path,
    )


def _snapshot_max_bytes(env: Mapping[str, str]) -> int:
    _, max_bytes = snapshot_read_limits(env)
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        raise ValueError("Invalid snapshot byte limit")
    return max_bytes


def _reject_json_constant(_value: str) -> NoReturn:
    raise ValueError("Invalid JSON constant")


def _read_snapshot(selected: str, max_bytes: int) -> Mapping[str, object]:
    fd = os.open(selected, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Snapshot is not a regular file")
        if snapshot_size_error(selected, max_bytes) or info.st_size > max_bytes:
            raise ValueError("Snapshot size check failed")
        with open(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise ValueError("Snapshot exceeds the byte limit")
    payload = cast(object, json.loads(data.decode("utf-8"), parse_constant=_reject_json_constant))
    if not isinstance(payload, dict):
        raise ValueError("Snapshot must be a JSON object")
    return cast(dict[str, object], payload)


def load_bridge_v1_flags(
    default_path: str | Path | None = None, *, env: Mapping[str, str] | None = None
) -> BridgeV1Flags:
    try:
        environ = os.environ if env is None else env
        selected, source = select_agy_config_path(
            environ,
            default_path=str(default_path) if default_path is not None else None,
            allow_legacy_hub=False,
        )
        origin = AgyConfigOrigin(selected_path=selected, path_source=source)
        snapshot = None if selected is None else _read_snapshot(selected, _snapshot_max_bytes(environ))
        return resolve_bridge_v1_flags(snapshot, environ, origin=origin)
    except Exception:
        return BridgeV1Flags(corrupt=True)
