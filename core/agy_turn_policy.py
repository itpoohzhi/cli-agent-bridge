"""Неизменяемая политика одного хода AGY и безопасная сводка без ввода-вывода."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, Literal

from core.lossless_contracts import (
    DEFAULT_SAFE_FRAME_BYTES as DEFAULT_SAFE_FRAME_BYTES,
    HARD_FRAME_CLAMP_BYTES,
    MIN_FRAME_BYTES,
)

ENVELOPE_RECONSTRUCT_FLAG: Final = "BRIDGE_AGY_ENVELOPE_RECONSTRUCT_ENABLED"
RESIDENT_FRAME_CLAMP_FLAG: Final = "AGY_RESIDENT_FRAME_CLAMP_ENABLED"
RESIDENT_CHUNKING_FLAG: Final = "AGY_RESIDENT_CHUNKING_ENABLED"
POOL_CANONICAL_USAGE_FLAG: Final = "AGY_POOL_CANONICAL_USAGE_ENABLED"
BRIDGE_DIAGNOSTICS_FLAG: Final = "AGY_BRIDGE_DIAGNOSTICS_ENABLED"
RESIDENT_FRAME_CLAMP_BYTES_KEY: Final = "frame_clamp_bytes"
RESIDENT_FRAME_CLAMP_BYTES_ENV: Final = "AGY_RESIDENT_FRAME_CLAMP_BYTES"

_BOOL_KEYS: Final = (
    ENVELOPE_RECONSTRUCT_FLAG,
    RESIDENT_FRAME_CLAMP_FLAG,
    RESIDENT_CHUNKING_FLAG,
    POOL_CANONICAL_USAGE_FLAG,
    BRIDGE_DIAGNOSTICS_FLAG,
)
_TURN_BOOLS: Final = (
    "cap_cutoff_enabled", "post_call_cutoff_enabled", "tool_json_repair_enabled",
)
_Snapshot = Mapping[str, object] | None
_BoolResolver = Callable[[str, Mapping[str, str], _Snapshot], tuple[bool, str]]
_FrameReason = Literal["invalid_frame_policy"]


@dataclass(frozen=True, slots=True)
class AgyTurnPolicy:
    """Эффективные флаги, лимит кадра и происхождение настроек на один ход."""

    generation: int = 0
    envelope_reconstruct_enabled: bool = False
    resident_frame_clamp_enabled: bool = False
    resident_chunking_enabled: bool = False
    pool_canonical_usage_enabled: bool = False
    diagnostics_enabled: bool = False
    frame_clamp_bytes: int | None = None
    frame_policy_valid: bool = True
    frame_policy_reason: _FrameReason | None = None
    corrupt: bool = False
    sources: tuple[tuple[str, str], ...] = ()

    @classmethod
    def default_policy(cls, generation: int = 0, *, corrupt: bool = False) -> AgyTurnPolicy:
        source = "corrupt_fallback" if corrupt else "default"
        keys = (*_BOOL_KEYS, RESIDENT_FRAME_CLAMP_BYTES_KEY)
        return cls(generation=generation, corrupt=corrupt, sources=tuple((k, source) for k in keys))


def _parse_frame_bytes(raw: object) -> int | None:
    if type(raw) is int:
        value = raw
    elif isinstance(raw, str) and (digits := raw.strip()).isdecimal():
        # Не строим огромное целое и не отбрасываем допустимые ведущие нули.
        value = 0
        for digit in digits:
            value = value * 10 + int(digit)
            if value > HARD_FRAME_CLAMP_BYTES:
                return None
    else:
        return None
    return value if MIN_FRAME_BYTES <= value <= HARD_FRAME_CLAMP_BYTES else None


def resolve_frame_clamp_bytes(
    snapshot: _Snapshot, env: Mapping[str, str], *, enabled: bool,
) -> tuple[int | None, bool, _FrameReason | None, str]:
    """Явный ошибочный лимит запрещает быстрый путь даже при корректном env."""
    if not enabled:
        return None, True, None, "default"
    if snapshot is not None and RESIDENT_FRAME_CLAMP_BYTES_KEY in snapshot:
        raw = snapshot[RESIDENT_FRAME_CLAMP_BYTES_KEY]
        source = "agy_dynamic_config"
    elif RESIDENT_FRAME_CLAMP_BYTES_ENV in env:
        raw = env[RESIDENT_FRAME_CLAMP_BYTES_ENV]
        source = "env"
    else:
        return None, True, None, "default"
    value = _parse_frame_bytes(raw)
    if value is None:
        return None, False, "invalid_frame_policy", source
    return value, True, None, source


def resolve_turn_policy(
    snapshot: _Snapshot,
    env: Mapping[str, str],
    *,
    bool_resolver: _BoolResolver,
    generation: int = 0,
    corrupt: bool = False,
) -> AgyTurnPolicy:
    """Все флаги вычисляются одним чистым резолвером по одному снимку."""
    if corrupt:
        return AgyTurnPolicy.default_policy(generation, corrupt=True)
    flags = tuple(bool_resolver(key, env, snapshot) for key in _BOOL_KEYS)
    envelope, clamp, chunking, usage, diagnostics = (value for value, _ in flags)
    size, valid, reason, source = resolve_frame_clamp_bytes(snapshot, env, enabled=clamp)
    sources = tuple((key, src) for key, (_, src) in zip(_BOOL_KEYS, flags, strict=True))
    return AgyTurnPolicy(
        generation=generation,
        envelope_reconstruct_enabled=envelope,
        resident_frame_clamp_enabled=clamp,
        resident_chunking_enabled=chunking,
        pool_canonical_usage_enabled=usage,
        diagnostics_enabled=diagnostics,
        frame_clamp_bytes=size,
        frame_policy_valid=valid,
        frame_policy_reason=reason,
        sources=(*sources, (RESIDENT_FRAME_CLAMP_BYTES_KEY, source)),
    )


def format_effective_policy_receipt(
    policy: AgyTurnPolicy,
    *,
    turn_flags: Mapping[str, bool | int] | None = None,
    event: Literal["startup", "reload", "disabled", "snapshot"] = "snapshot",
) -> dict[str, object]:
    """В журнал попадают только разрешённые поля, без исходного конфига и путей."""
    if type(event) is not str or event not in ("startup", "reload", "disabled", "snapshot"):
        event = "snapshot"
    size = policy.frame_clamp_bytes
    invalid = policy.frame_policy_reason == "invalid_frame_policy"
    receipt: dict[str, object] = {
        "event": event,
        "generation": policy.generation if type(policy.generation) is int else 0,
        "E": policy.envelope_reconstruct_enabled is True,
        "L": policy.resident_frame_clamp_enabled is True,
        "C": policy.resident_chunking_enabled is True,
        "U": policy.pool_canonical_usage_enabled is True,
        "D": policy.diagnostics_enabled is True,
        "frame_clamp_bytes": size if type(size) is int else None,
        "frame_policy_valid": policy.frame_policy_valid is True,
        "frame_policy_reason": "invalid_frame_policy" if invalid else None,
        "corrupt": policy.corrupt is True,
    }
    if turn_flags is not None:
        if type(count := turn_flags.get("max_calls")) is int:
            receipt["max_calls"] = count
        for key in _TURN_BOOLS:
            if type(flag := turn_flags.get(key)) is bool:
                receipt[key] = flag
    return receipt
