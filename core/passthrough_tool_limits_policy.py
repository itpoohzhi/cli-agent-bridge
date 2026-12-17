"""Чистая политика выравнивания лимитов tool_calls для passthrough-адаптера."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

MIN_TOOL_CALLS_LIMIT = 1
SAFE_ACCUMULATOR_FLOOR = 64
HARD_TOOL_CALLS_CEILING = 512

LimitSource = Literal[
    "safe_floor",
    "effective_agy_cap",
    "bridge_max_parallel_calls",
    "explicit_accumulator_floor",
]


def _validate_optional_limit(value: object, field_name: str) -> int | None:
    """Проверить необязательный лимит: None или целое число в 1..512."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer, got {type(value).__name__}")
    if value < MIN_TOOL_CALLS_LIMIT or value > HARD_TOOL_CALLS_CEILING:
        bounds = f"{MIN_TOOL_CALLS_LIMIT}..{HARD_TOOL_CALLS_CEILING}"
        raise ValueError(f"{field_name} must be in {bounds}, got {value}")
    return value


@dataclass(frozen=True, slots=True)
class PassthroughToolLimitsInput:
    """Входные лимиты tool_calls для вычисления единого потолка аккумулятора."""

    effective_agy_cap: int | None = None
    bridge_max_parallel_calls: int | None = None
    explicit_accumulator_floor: int | None = None


@dataclass(frozen=True, slots=True)
class PassthroughToolLimitsDecision:
    """Неизменяемое решение политики лимитов tool_calls passthrough-слоя."""

    accumulator_max_keys: int
    max_parallel_calls: int
    winning_source: LimitSource
    diagnostics: tuple[str, ...] = ()


def _select_winning_limit(
    effective_agy_cap: int | None,
    bridge_max_parallel_calls: int | None,
    explicit_accumulator_floor: int | None,
) -> tuple[int, LimitSource]:
    """Выбрать максимальный лимит и источник, определивший итоговое значение."""
    best_value = SAFE_ACCUMULATOR_FLOOR
    winning_source: LimitSource = "safe_floor"
    candidates: tuple[tuple[LimitSource, int | None], ...] = (
        ("effective_agy_cap", effective_agy_cap),
        ("bridge_max_parallel_calls", bridge_max_parallel_calls),
        ("explicit_accumulator_floor", explicit_accumulator_floor),
    )
    for source, candidate in candidates:
        if candidate is not None and candidate > best_value:
            best_value = candidate
            winning_source = source
    return (best_value, winning_source)


def _collect_diagnostics(
    resolved_limit: int,
    winning_source: LimitSource,
    policy_input: PassthroughToolLimitsInput,
) -> tuple[str, ...]:
    """Собрать диагностические сообщения о поднятии более низких лимитов."""
    messages: list[str] = []
    explicit_floor = policy_input.explicit_accumulator_floor
    if explicit_floor is not None and explicit_floor < resolved_limit:
        messages.append(
            f"explicit_accumulator_floor={explicit_floor} elevated to {resolved_limit} by {winning_source}"
        )
    bridge_cap = policy_input.bridge_max_parallel_calls
    if bridge_cap is not None and bridge_cap < resolved_limit:
        messages.append(
            f"bridge_max_parallel_calls={bridge_cap} elevated to {resolved_limit} by {winning_source}"
        )
    agy_cap = policy_input.effective_agy_cap
    if agy_cap is not None and agy_cap < SAFE_ACCUMULATOR_FLOOR:
        messages.append(
            f"effective_agy_cap={agy_cap} raised to safe_floor={SAFE_ACCUMULATOR_FLOOR}"
        )
    return tuple(messages)


def resolve_passthrough_tool_limits(
    policy_input: PassthroughToolLimitsInput,
) -> PassthroughToolLimitsDecision:
    """Вычислить согласованные лимиты аккумулятора и параллельных tool_calls."""
    agy_cap = _validate_optional_limit(
        policy_input.effective_agy_cap, "effective_agy_cap"
    )
    bridge_cap = _validate_optional_limit(
        policy_input.bridge_max_parallel_calls, "bridge_max_parallel_calls"
    )
    explicit_floor = _validate_optional_limit(
        policy_input.explicit_accumulator_floor, "explicit_accumulator_floor"
    )
    validated = PassthroughToolLimitsInput(
        effective_agy_cap=agy_cap,
        bridge_max_parallel_calls=bridge_cap,
        explicit_accumulator_floor=explicit_floor,
    )
    resolved_limit, winning_source = _select_winning_limit(
        agy_cap,
        bridge_cap,
        explicit_floor,
    )
    diagnostics = _collect_diagnostics(resolved_limit, winning_source, validated)
    return PassthroughToolLimitsDecision(
        accumulator_max_keys=resolved_limit,
        max_parallel_calls=resolved_limit,
        winning_source=winning_source,
        diagnostics=diagnostics,
    )


def effective_accumulator_max_keys(
    *,
    effective_agy_cap: int | None = None,
    bridge_max_parallel_calls: int | None = None,
    explicit_accumulator_floor: int | None = None,
) -> int:
    """Вернуть эффективный лимит ключей аккумулятора для коротких вызовов адаптера."""
    decision = resolve_passthrough_tool_limits(
        PassthroughToolLimitsInput(
            effective_agy_cap=effective_agy_cap,
            bridge_max_parallel_calls=bridge_max_parallel_calls,
            explicit_accumulator_floor=explicit_accumulator_floor,
        )
    )
    return decision.accumulator_max_keys
