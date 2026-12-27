# pyright: strict
"""Чистый расчёт лимитов маршрута и разрешение снэпшота на одну попытку."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

RouteKey = tuple[str, str]
Status = Literal["verified", "provisional", "unknown"]
Mode = Literal["off", "shadow", "enforce"]
Injection = Literal["inject", "omit"]


@dataclass(frozen=True, slots=True)
class LimitFact:
    value: int | None
    status: Status


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    context: LimitFact
    output: LimitFact
    safe_input: LimitFact
    effective_bp: int
    injection: Injection


@dataclass(frozen=True, slots=True)
class TokenPolicy:
    unknown_context: int
    unknown_output: int
    reserve_tokens: int
    route_output_override: int | None = None


@dataclass(frozen=True, slots=True)
class TokenLimits:
    effective_context_window: int
    max_output_tokens: int
    safe_input_tokens: int


@dataclass(frozen=True, slots=True)
class FrameCaps:
    stdin: int
    stdout: int


@dataclass(frozen=True, slots=True)
class OutputCaps:
    stdout_queue_bytes: int
    aggregate_output_bytes: int
    accumulator_bytes: int


@dataclass(frozen=True, slots=True)
class BodyCaps:
    request: int
    response: int


@dataclass(frozen=True, slots=True)
class ByteCaps:
    frame_max_bytes: FrameCaps
    output: OutputCaps
    http_body: BodyCaps


@dataclass(frozen=True, slots=True)
class WireEnvelope:
    in_milli_bpt: int
    out_milli_bpt: int
    stdin_overhead_bytes: int
    stdout_overhead_bytes: int


@dataclass(frozen=True, slots=True)
class RetentionEnvelope:
    queue_overhead_bytes: int
    accumulator_factor_milli: int
    accumulator_overhead_bytes: int


@dataclass(frozen=True, slots=True)
class TransportProfile:
    wire: WireEnvelope
    retention: RetentionEnvelope
    floor: ByteCaps
    hard_ceiling: ByteCaps


@dataclass(frozen=True, slots=True)
class MemoryProfile:
    base_rss_bytes: int
    copy_factor: int
    margin_milli: int


@dataclass(frozen=True, slots=True)
class SizingDecision:
    tokens: TokenLimits
    bytes: ByteCaps
    injection: Injection
    slot_rss_bytes: int
    source: ModelCapabilities | None


@dataclass(frozen=True, slots=True)
class RouteSizing:
    legacy: SizingDecision
    candidate: SizingDecision | None


@dataclass(frozen=True, slots=True)
class SizingSnapshot:
    generation: int
    mode: Mode
    routes: Mapping[RouteKey, RouteSizing]


@dataclass(frozen=True, slots=True)
class AttemptSizing:
    generation: int
    mode: Mode
    applied: SizingDecision
    shadow: SizingDecision | None


_Dimensions = tuple[int, int, int, int, int, int, int]
_DIMENSIONS = (
    "stdin_frame",
    "stdout_frame",
    "stdout_queue",
    "aggregate_output",
    "accumulator",
    "http_request",
    "http_response",
)


def _ceil_milli(value: int) -> int:
    return (value + 999) // 1_000


def _fact_value(fact: LimitFact, name: str) -> int | None:
    value = fact.value
    if fact.status == "unknown":
        if value is not None:
            raise ValueError(f"{name}: unknown requires None")
        return None
    if value is None or type(value) is not int or value <= 0:
        raise ValueError(f"{name}: {fact.status} requires a positive integer")
    return value


def _build_tokens(caps: ModelCapabilities, policy: TokenPolicy) -> TokenLimits:
    if type(caps.effective_bp) is not int or not 0 < caps.effective_bp <= 10_000:
        raise ValueError("effective_bp out of range")
    reserve = policy.reserve_tokens
    if type(reserve) is not int or reserve < 0:
        raise ValueError("invalid reserve_tokens")
    context = _fact_value(caps.context, "context") or policy.unknown_context
    declared = _fact_value(caps.output, "output") or policy.unknown_output
    if any(type(value) is not int or value <= 0 for value in (context, declared)):
        raise ValueError("invalid token fallback")
    effective = context * caps.effective_bp // 10_000
    output = min(declared, effective - reserve - 1)
    override = policy.route_output_override
    if override is not None:
        if type(override) is not int:
            raise ValueError("invalid route_output_override")
        output = min(output, override)
    if output <= 0:
        raise ValueError("non-positive output limit")
    available = effective - reserve - output
    safe_input = _fact_value(caps.safe_input, "safe_input")
    return TokenLimits(effective, output, min(available, safe_input or available))


def _byte_values(caps: ByteCaps) -> _Dimensions:
    return (
        caps.frame_max_bytes.stdin,
        caps.frame_max_bytes.stdout,
        caps.output.stdout_queue_bytes,
        caps.output.aggregate_output_bytes,
        caps.output.accumulator_bytes,
        caps.http_body.request,
        caps.http_body.response,
    )


def _build_bytes(
    limits: TokenLimits, reserve: int, profile: TransportProfile
) -> ByteCaps:
    wire, retention = profile.wire, profile.retention
    if min(wire.in_milli_bpt, wire.out_milli_bpt) <= 0:
        raise ValueError("non-positive bytes per token")
    if retention.accumulator_factor_milli < 1_000:
        raise ValueError("accumulator_factor_milli below 1000")
    overheads = (
        wire.stdin_overhead_bytes,
        wire.stdout_overhead_bytes,
        retention.queue_overhead_bytes,
        retention.accumulator_overhead_bytes,
    )
    if min(overheads) < 0:
        raise ValueError("negative byte overhead")
    input_bytes = _ceil_milli((limits.safe_input_tokens + reserve) * wire.in_milli_bpt)
    output_bytes = _ceil_milli(limits.max_output_tokens * wire.out_milli_bpt)
    stdin = input_bytes + wire.stdin_overhead_bytes
    stdout = output_bytes + wire.stdout_overhead_bytes
    queue = max(stdout + retention.queue_overhead_bytes, profile.floor.frame_max_bytes.stdout)
    accumulator = (
        _ceil_milli(stdout * retention.accumulator_factor_milli)
        + retention.accumulator_overhead_bytes
    )
    demands = (stdin, stdout, queue, stdout, accumulator, stdin, stdout)
    needs = tuple(
        max(floor, demand)
        for floor, demand in zip(_byte_values(profile.floor), demands, strict=True)
    )
    ceilings = _byte_values(profile.hard_ceiling)
    for dim, need, ceiling in zip(_DIMENSIONS, needs, ceilings, strict=True):
        if ceiling < need:
            raise ValueError(f"ceiling_below_need:{dim}:need={need}:ceiling={ceiling}")
    stdin, stdout, queue, aggregate, accumulator, request, response = needs
    return ByteCaps(
        FrameCaps(stdin, stdout),
        OutputCaps(queue, aggregate, accumulator),
        BodyCaps(request, response),
    )


def compute_slot_rss_bytes(byte_caps: ByteCaps, memory: MemoryProfile) -> int:
    """Вернуть консервативный резерв памяти с округлением вверх до байта."""
    if type(memory.base_rss_bytes) is not int or memory.base_rss_bytes < 0:
        raise ValueError("base_rss_bytes must be a non-negative integer")
    if type(memory.copy_factor) is not int or memory.copy_factor < 1:
        raise ValueError("copy_factor must be a positive integer")
    if type(memory.margin_milli) is not int or memory.margin_milli < 1_000:
        raise ValueError("margin_milli must be an integer of at least 1000")
    unscaled = memory.base_rss_bytes + memory.copy_factor * sum(_byte_values(byte_caps))
    return _ceil_milli(unscaled * memory.margin_milli)


def build_model_sizing(
    caps: ModelCapabilities,
    transport: TransportProfile,
    tokens: TokenPolicy,
    memory: MemoryProfile,
) -> SizingDecision:
    """Рассчитать и проверить лимиты кандидата для одного маршрута."""
    limits = _build_tokens(caps, tokens)
    byte_caps = _build_bytes(limits, tokens.reserve_tokens, transport)
    rss = compute_slot_rss_bytes(byte_caps, memory)
    return SizingDecision(limits, byte_caps, caps.injection, rss, caps)


def _canonical_key(key: RouteKey) -> RouteKey:
    backend_id, model_id = key
    return backend_id.strip().lower(), model_id.strip().lower()


def build_snapshot(
    generation: int,
    mode: Mode,
    entries: Iterable[tuple[RouteKey, RouteSizing]],
) -> SizingSnapshot:
    """Собрать неизменяемый индекс маршрутов и отклонить дубликаты ключей."""
    index: dict[RouteKey, RouteSizing] = {}
    for key, entry in entries:
        canonical = _canonical_key(key)
        if canonical in index:
            raise ValueError(f"duplicate_canonical_key:{canonical}")
        index[canonical] = entry
    return SizingSnapshot(generation, mode, MappingProxyType(index))


def resolve_model_sizing(
    snapshot: SizingSnapshot, key: RouteKey
) -> AttemptSizing | None:
    """Выбрать заранее рассчитанное решение для новой попытки."""
    canonical = _canonical_key(key)
    entry = snapshot.routes.get(canonical)
    if entry is None:
        return None
    mode = snapshot.mode
    if mode != "enforce":
        shadow = entry.candidate if mode == "shadow" else None
        return AttemptSizing(snapshot.generation, mode, entry.legacy, shadow)
    if entry.candidate is None:
        raise ValueError(f"missing_candidate_for_enforce:{canonical}")
    return AttemptSizing(snapshot.generation, mode, entry.candidate, None)
