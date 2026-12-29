"""Измерение пользовательского NDJSON-кадра и безопасные поля телеметрии."""

from __future__ import annotations

from collections.abc import Mapping, Set as AbstractSet
from dataclasses import dataclass, field
from typing import Final, Literal, cast, get_args

from adapters.stdio_drivers.agy_config import encode_json_bytes
from core.agy_extended_frame_policy import bounded_frame_ceiling
from core.context_overflow_wire import build_context_overflow_request_error
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES, MIN_FRAME_BYTES

FallbackCategory = Literal[
    "frame_oversize",
    "delta_frame_oversize",
    "zero_canon",
    "slot_unavailable",
    "invalid_frame_policy",
    "ineligible",
    "unknown",
]
WarmDeltaReason = Literal[
    "resumed",
    "prompt_rewritten",
    "shape_changed",
    "delta_frame_oversize",
    "checkpoint_mismatch",
    "echo_mismatch",
    "ineligible",
    "unknown",
]
_FALLBACK_CATEGORIES: Final[frozenset[str]] = frozenset(get_args(FallbackCategory))
_WARM_DELTA_REASONS: Final[frozenset[str]] = frozenset(get_args(WarmDeltaReason))


@dataclass(frozen=True, slots=True)
class FrameMeasurement:
    frame_bytes: bytes | None = field(repr=False)
    encoded_frame_bytes: int
    threshold_bytes: int
    accepted: bool
    fallback_category: FallbackCategory | None = None


def resolve_effective_threshold(
    clamp_bytes: int | None = None,
    *,
    policy_valid: bool = True,
    base_limit: int | None = None,
    max_ceiling: int = HARD_FRAME_CLAMP_BYTES,
) -> tuple[int, bool, FallbackCategory | None]:
    if type(max_ceiling) is not int:
        return HARD_FRAME_CLAMP_BYTES, False, "invalid_frame_policy"
    cap = bounded_frame_ceiling(max_ceiling)
    if base_limit is None:
        ceiling = cap
    else:
        if type(base_limit) is not int or base_limit < MIN_FRAME_BYTES:
            return HARD_FRAME_CLAMP_BYTES, False, "invalid_frame_policy"
        ceiling = min(base_limit, cap)
    if not policy_valid:
        return ceiling, False, "invalid_frame_policy"
    if clamp_bytes is None:
        return ceiling, True, None
    if type(clamp_bytes) is not int or not MIN_FRAME_BYTES <= clamp_bytes <= cap:
        return ceiling, False, "invalid_frame_policy"
    return min(clamp_bytes, ceiling), True, None


def build_user_frame_payload(
    prompt: str,
    turn_context: Mapping[str, object] | None,
    internal_ctx_keys: AbstractSet[str],
) -> dict[str, object]:
    message = {"role": "user", "content": [{"type": "text", "text": prompt}]}
    payload: dict[str, object] = {"type": "user", "event": "user", "message": message}
    for key, value in (turn_context or {}).items():
        if key not in internal_ctx_keys and key not in payload:
            payload[key] = value
    return payload


def measure_user_frame(
    prompt: str,
    turn_context: Mapping[str, object] | None,
    internal_ctx_keys: AbstractSet[str],
    *,
    threshold_bytes: int = HARD_FRAME_CLAMP_BYTES,
    max_ceiling: int = HARD_FRAME_CLAMP_BYTES,
) -> FrameMeasurement:
    payload = build_user_frame_payload(prompt, turn_context, internal_ctx_keys)
    frame = encode_json_bytes(payload) + b"\n"
    encoded_frame_bytes = len(frame)
    cap = bounded_frame_ceiling(max_ceiling) if type(max_ceiling) is int else HARD_FRAME_CLAMP_BYTES
    threshold_bytes = min(threshold_bytes, cap)
    accepted = encoded_frame_bytes <= threshold_bytes
    return FrameMeasurement(
        frame_bytes=frame if accepted else None,
        encoded_frame_bytes=encoded_frame_bytes,
        threshold_bytes=threshold_bytes,
        accepted=accepted,
        fallback_category=None if accepted else "frame_oversize",
    )


def checked_frame_bytes(measurement: FrameMeasurement, prompt: str) -> bytes:
    if measurement.accepted and measurement.frame_bytes is not None:
        return measurement.frame_bytes
    raise build_context_overflow_request_error(
        detail=(
            f"resident single-line stdin frame ({measurement.encoded_frame_bytes} B) "
            f"exceeds HARD_FRAME_CLAMP_BYTES ({measurement.threshold_bytes} B)"
        ),
        prompt_raw=prompt.encode("utf-8"),
        reason="frame_oversize",
    )


def encode_checked_user_frame(
    prompt: str,
    turn_context: Mapping[str, object] | None,
    internal_ctx_keys: AbstractSet[str],
) -> bytes:
    measurement = measure_user_frame(prompt, turn_context, internal_ctx_keys)
    return checked_frame_bytes(measurement, prompt)


def safe_fallback_category(raw: object) -> FallbackCategory:
    if type(raw) is str and raw in _FALLBACK_CATEGORIES:
        return cast(FallbackCategory, raw)
    return "unknown"


def safe_warm_delta_reason(raw: object) -> WarmDeltaReason:
    if type(raw) is str and raw in _WARM_DELTA_REASONS:
        return cast(WarmDeltaReason, raw)
    return "unknown"


def decision_telemetry_fields(
    *,
    encoded_frame_bytes: int | None = None,
    threshold_bytes: int | None = None,
    fallback_category: object = None,
    warm_delta_reason: object = None,
) -> dict[str, int | str]:
    """Включает только переданные числа и причины из закрытых списков."""
    fields: dict[str, int | str] = {}
    if type(encoded_frame_bytes) is int and encoded_frame_bytes >= 0:
        fields["encoded_frame_bytes"] = encoded_frame_bytes
    if type(threshold_bytes) is int and threshold_bytes >= 0:
        fields["threshold_bytes"] = threshold_bytes
    if fallback_category is not None:
        fields["fallback_category"] = safe_fallback_category(fallback_category)
    if warm_delta_reason is not None:
        fields["warm_delta_reason"] = safe_warm_delta_reason(warm_delta_reason)
    return fields
