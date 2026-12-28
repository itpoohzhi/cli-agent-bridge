# pyright: strict
"""Проверки чистого расчёта лимитов и разрешения маршрутов."""

import ast
from dataclasses import replace
from fractions import Fraction
from math import ceil
from pathlib import Path
from random import Random
from types import MappingProxyType

import pytest

from core import model_sizing
from core.model_sizing import (
    AttemptSizing,
    BodyCaps,
    ByteCaps,
    FrameCaps,
    Injection,
    LimitFact,
    MemoryProfile,
    Mode,
    ModelCapabilities,
    OutputCaps,
    RetentionEnvelope,
    RouteKey,
    RouteSizing,
    TokenLimits,
    TokenPolicy,
    TransportProfile,
    WireEnvelope,
    build_model_sizing,
    build_snapshot,
    compute_slot_rss_bytes,
    resolve_model_sizing,
)

MIB = 1024**2
MEMORY = MemoryProfile(64 * MIB, 3, 1250)
POLICY = TokenPolicy(128_000, 32_000, 16_384)
UNKNOWN = LimitFact(None, "unknown")
OPENKODO = ("openkodo", "deepseek-v4.1-flash")
OPENCODE_GO = ("opencode-go", "deepseek-v4.1-flash")
DIMENSIONS = (
    "stdin_frame",
    "stdout_frame",
    "stdout_queue",
    "aggregate_output",
    "accumulator",
    "http_request",
    "http_response",
)


def _uniform_caps(value: int) -> ByteCaps:
    return ByteCaps(
        FrameCaps(value, value), OutputCaps(value, value, value), BodyCaps(value, value)
    )


TRANSPORT = TransportProfile(
    WireEnvelope(8_000, 256_000, 4096, 4096),
    RetentionEnvelope(65_536, 1000, 65_536),
    ByteCaps(
        FrameCaps(4 * MIB, 4 * MIB),
        OutputCaps(8 * MIB, 16 * MIB, 16 * MIB),
        BodyCaps(4 * MIB, 16 * MIB),
    ),
    _uniform_caps(256 * MIB),
)


def _capabilities(
    context: int | None,
    output: int | None,
    safe_input: int | None = None,
    effective_bp: int = 10_000,
    injection: Injection = "inject",
) -> ModelCapabilities:
    return ModelCapabilities(
        UNKNOWN if context is None else LimitFact(context, "verified"),
        UNKNOWN if output is None else LimitFact(output, "provisional"),
        UNKNOWN if safe_input is None else LimitFact(safe_input, "verified"),
        effective_bp,
        injection,
    )


def _values(caps: ByteCaps) -> tuple[int, ...]:
    return (
        caps.frame_max_bytes.stdin,
        caps.frame_max_bytes.stdout,
        caps.output.stdout_queue_bytes,
        caps.output.aggregate_output_bytes,
        caps.output.accumulator_bytes,
        caps.http_body.request,
        caps.http_body.response,
    )


def _as_caps(values: tuple[int, ...]) -> ByteCaps:
    stdin, stdout, queue, aggregate, accumulator, request, response = values
    return ByteCaps(
        FrameCaps(stdin, stdout),
        OutputCaps(queue, aggregate, accumulator),
        BodyCaps(request, response),
    )


def test_domain_ast_purity() -> None:
    source = Path(model_sizing.__file__).read_text(encoding="utf-8")
    forbidden_imports = {"os", "io", "json", "yaml", "subprocess", "socket", "logging"}
    forbidden_names = {"environ", "open"}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert forbidden_imports.isdisjoint(
                alias.name.split(".")[0] for alias in node.names
            )
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in forbidden_imports
            assert forbidden_names.isdisjoint(alias.name for alias in node.names)
        if isinstance(node, ast.Name):
            assert node.id not in forbidden_names
        if isinstance(node, ast.Attribute):
            assert node.attr not in forbidden_names


@pytest.mark.parametrize(
    ("caps", "expected"),
    [
        pytest.param(
            _capabilities(200_000, 32_000),
            TokenLimits(200_000, 32_000, 151_616),
            id="200k",
        ),
        pytest.param(
            _capabilities(272_000, 128_000, effective_bp=9500),
            TokenLimits(258_400, 128_000, 114_016),
            id="gpt-6.3-astra",
        ),
        pytest.param(
            _capabilities(500_000, 64_000, 340_000, 9500),
            TokenLimits(475_000, 64_000, 340_000),
            id="gpt-6.1-sol",
        ),
        pytest.param(
            _capabilities(1_000_000, 65_536),
            TokenLimits(1_000_000, 65_536, 918_080),
            id="openkodo-deepseek-v4.1-flash",
        ),
        pytest.param(
            _capabilities(1_000_000, 384_000),
            TokenLimits(1_000_000, 384_000, 599_616),
            id="opencode-go-deepseek-v4.1-flash",
        ),
        pytest.param(
            _capabilities(1_024_000, 128_000),
            TokenLimits(1_024_000, 128_000, 879_616),
            id="step-5",
        ),
        pytest.param(
            _capabilities(4_194_304, 512_000, injection="omit"),
            TokenLimits(4_194_304, 512_000, 3_665_920),
            id="subq-savant-1.4-free",
        ),
        pytest.param(
            _capabilities(None, None),
            TokenLimits(128_000, 32_000, 79_616),
            id="unknown",
        ),
    ],
)
def test_model_classes(caps: ModelCapabilities, expected: TokenLimits) -> None:
    decision = build_model_sizing(caps, TRANSPORT, POLICY, MEMORY)
    assert decision.tokens == expected
    assert decision.injection == caps.injection
    assert decision.source is caps


def _random_caps(rng: Random) -> ModelCapabilities:
    context = rng.choice(
        [None, 200_000, 272_000, 500_000, 1_000_000, 1_024_000, 4_194_304]
    )
    return _capabilities(
        context,
        rng.choice([None, rng.randint(1, 512_000)]),
        rng.choice([None, rng.randint(1, 4_194_304)]),
        rng.randint(5_000, 10_000),
        rng.choice(("inject", "omit")),
    )


def _random_transport(rng: Random) -> TransportProfile:
    return TransportProfile(
        WireEnvelope(
            rng.randint(1, 8_000),
            rng.randint(1, 256_000),
            rng.randint(0, MIB),
            rng.randint(0, MIB),
        ),
        RetentionEnvelope(
            rng.randint(0, MIB), rng.randint(1_000, 1_500), rng.randint(0, MIB)
        ),
        _as_caps(tuple(rng.randint(0, 16 * MIB) for _ in DIMENSIONS)),
        TRANSPORT.hard_ceiling,
    )


def _check_byte_invariants(
    actual: ByteCaps,
    limits: TokenLimits,
    reserve: int,
    profile: TransportProfile,
) -> None:
    wire, retention = profile.wire, profile.retention
    input_bytes = ceil(
        Fraction((limits.safe_input_tokens + reserve) * wire.in_milli_bpt, 1000)
    )
    output_bytes = ceil(Fraction(limits.max_output_tokens * wire.out_milli_bpt, 1000))
    request = input_bytes + wire.stdin_overhead_bytes
    response = output_bytes + wire.stdout_overhead_bytes
    queue = max(
        response + retention.queue_overhead_bytes, profile.floor.frame_max_bytes.stdout
    )
    accumulator = ceil(Fraction(response * retention.accumulator_factor_milli, 1000))
    accumulator += retention.accumulator_overhead_bytes
    demands = (request, response, queue, response, accumulator, request, response)
    for cap, floor, demand, ceiling in zip(
        _values(actual),
        _values(profile.floor),
        demands,
        _values(profile.hard_ceiling),
        strict=True,
    ):
        assert cap == max(floor, demand) <= ceiling
    assert actual.output.stdout_queue_bytes >= max(
        profile.floor.output.stdout_queue_bytes, actual.frame_max_bytes.stdout
    )


def test_property_500() -> None:
    rng = Random(20261227)
    for _ in range(500):
        caps = _random_caps(rng)
        transport = _random_transport(rng)
        policy = replace(
            POLICY,
            reserve_tokens=rng.randint(0, 20_000),
            route_output_override=rng.choice([None, rng.randint(1, 512_000)]),
        )
        decision = build_model_sizing(caps, transport, policy, MEMORY)
        effective, output, safe_input = (
            decision.tokens.effective_context_window,
            decision.tokens.max_output_tokens,
            decision.tokens.safe_input_tokens,
        )
        assert (
            effective
            == (caps.context.value or policy.unknown_context)
            * caps.effective_bp
            // 10_000
        )
        declared = caps.output.value or policy.unknown_output
        assert output == min(
            declared,
            effective - policy.reserve_tokens - 1,
            policy.route_output_override or declared,
        )
        available = effective - policy.reserve_tokens - output
        assert safe_input == min(available, caps.safe_input.value or available)
        assert min(effective, output, safe_input) > 0
        assert safe_input + output + policy.reserve_tokens <= effective
        _check_byte_invariants(
            decision.bytes, decision.tokens, policy.reserve_tokens, transport
        )
        unscaled = MEMORY.base_rss_bytes + MEMORY.copy_factor * sum(
            _values(decision.bytes)
        )
        assert decision.slot_rss_bytes == ceil(
            Fraction(unscaled * MEMORY.margin_milli, 1000)
        )


@pytest.mark.parametrize(("index", "dimension"), list(enumerate(DIMENSIONS)))
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_ceiling_boundary(index: int, dimension: str, offset: int) -> None:
    caps = _capabilities(4_194_304, 512_000)
    wire = TRANSPORT.wire
    input_demand = 3_682_304 * 8 + wire.stdin_overhead_bytes
    output_demand = 512_000 * 256 + wire.stdout_overhead_bytes
    demands = (
        input_demand,
        output_demand,
        output_demand + 65_536,
        output_demand,
        output_demand + 65_536,
        input_demand,
        output_demand,
    )
    ceilings = list(_values(TRANSPORT.hard_ceiling))
    ceilings[index] = demands[index] + offset
    transport = replace(TRANSPORT, hard_ceiling=_as_caps(tuple(ceilings)))
    if offset < 0:
        message = f"ceiling_below_need:{dimension}:need={demands[index]}:ceiling={ceilings[index]}"
        with pytest.raises(ValueError) as error:
            build_model_sizing(caps, transport, POLICY, MEMORY)
        assert str(error.value) == message
    else:
        assert (
            _values(build_model_sizing(caps, transport, POLICY, MEMORY).bytes)
            == demands
        )


def test_floor_also_requires_sufficient_ceiling() -> None:
    caps = _capabilities(200_000, 32_000)
    ceiling = replace(
        TRANSPORT.hard_ceiling,
        output=replace(
            TRANSPORT.hard_ceiling.output,
            stdout_queue_bytes=16 * MIB - 1,
        ),
    )
    floor = replace(
        TRANSPORT.floor,
        output=replace(TRANSPORT.floor.output, stdout_queue_bytes=16 * MIB),
    )
    with pytest.raises(
        ValueError,
        match=r"^ceiling_below_need:stdout_queue:need=16777216:ceiling=16777215$",
    ):
        build_model_sizing(
            caps, replace(TRANSPORT, floor=floor, hard_ceiling=ceiling), POLICY, MEMORY
        )


@pytest.mark.parametrize("field", ["context", "output", "safe_input"])
@pytest.mark.parametrize(
    "fact",
    [
        LimitFact(0, "verified"),
        LimitFact(-1, "provisional"),
        LimitFact(True, "verified"),
        LimitFact(False, "provisional"),
        LimitFact(1, "unknown"),
        LimitFact(None, "verified"),
        LimitFact(None, "provisional"),
    ],
)
def test_rejects_invalid_limit_fact(field: str, fact: LimitFact) -> None:
    caps = replace(_capabilities(200_000, 32_000), **{field: fact})
    with pytest.raises(ValueError, match=f"^{field}:"):
        build_model_sizing(caps, TRANSPORT, POLICY, MEMORY)


@pytest.mark.parametrize("field", ["unknown_context", "unknown_output"])
@pytest.mark.parametrize("value", [0, -1, True])
def test_rejects_invalid_unknown_fallback(field: str, value: int) -> None:
    with pytest.raises(ValueError, match="invalid token fallback"):
        build_model_sizing(
            _capabilities(None, None),
            TRANSPORT,
            replace(POLICY, **{field: value}),
            MEMORY,
        )


@pytest.mark.parametrize("basis_points", [0, -1, True, 10_001])
def test_rejects_invalid_effective_basis_points(basis_points: int) -> None:
    with pytest.raises(ValueError, match="effective_bp out of range"):
        build_model_sizing(
            _capabilities(200_000, 32_000, effective_bp=basis_points),
            TRANSPORT,
            POLICY,
            MEMORY,
        )


def test_reserve_and_override_leave_room_for_input() -> None:
    caps = _capabilities(10, 100)
    limit = build_model_sizing(
        caps, TRANSPORT, replace(POLICY, reserve_tokens=8), MEMORY
    )
    assert limit.tokens == TokenLimits(10, 1, 1)
    policy = replace(POLICY, reserve_tokens=0, route_output_override=3)
    assert build_model_sizing(caps, TRANSPORT, policy, MEMORY).tokens == TokenLimits(
        10, 3, 7
    )
    with pytest.raises(ValueError, match="non-positive output limit"):
        build_model_sizing(caps, TRANSPORT, replace(POLICY, reserve_tokens=9), MEMORY)


def test_rejects_envelopes_that_undercount_output() -> None:
    caps = _capabilities(200_000, 32_000)
    for retention in (RetentionEnvelope(-1, 1000, 0), RetentionEnvelope(0, 999, 0)):
        with pytest.raises(ValueError):
            build_model_sizing(
                caps, replace(TRANSPORT, retention=retention), POLICY, MEMORY
            )


def _route(output: int) -> RouteSizing:
    candidate = build_model_sizing(
        _capabilities(1_000_000, output), TRANSPORT, POLICY, MEMORY
    )
    legacy = replace(
        candidate,
        tokens=TokenLimits(200_000, 32_000, 151_616),
        injection="omit",
        source=None,
    )
    return RouteSizing(legacy, candidate)


def test_snapshot_rejects_duplicate_canonical_key_in_either_order() -> None:
    entries = [
        (("openkodo", " DeepSeek-V4.1-Flash "), _route(65_536)),
        (("OPENKODO", "deepseek-v4.1-flash"), _route(384_000)),
    ]
    for ordered in (entries, entries[::-1]):
        with pytest.raises(ValueError) as error:
            build_snapshot(1, "enforce", ordered)
        assert str(error.value) == f"duplicate_canonical_key:{OPENKODO}"


def test_snapshot_order_independent_and_immutable() -> None:
    entries: list[tuple[RouteKey, RouteSizing]] = [
        (OPENKODO, _route(65_536)),
        (OPENCODE_GO, _route(384_000)),
    ]
    first = build_snapshot(1, "enforce", entries)
    second = build_snapshot(1, "enforce", reversed(entries))
    entries.clear()
    assert first == second
    assert isinstance(first.routes, MappingProxyType)
    for key, output in ((OPENKODO, 65_536), (OPENCODE_GO, 384_000)):
        attempt = resolve_model_sizing(first, key)
        assert attempt == resolve_model_sizing(second, key)
        assert attempt is not None
        assert attempt.applied.tokens.max_output_tokens == output


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
def test_resolve_modes_and_unknown_key(mode: Mode) -> None:
    entry = _route(65_536)
    assert entry.candidate is not None
    snapshot = build_snapshot(7, mode, [((" OPENKODO", "DeepSeek-V4.1-Flash "), entry)])
    applied = entry.candidate if mode == "enforce" else entry.legacy
    shadow = entry.candidate if mode == "shadow" else None
    res = resolve_model_sizing(snapshot, ("OpenKodo ", " DEEPSEEK-V4.1-FLASH"))
    assert res == AttemptSizing(7, mode, applied, shadow)
    assert res is not None and res.applied is applied and res.shadow is shadow
    assert resolve_model_sizing(snapshot, OPENCODE_GO) is None


def test_off_bootstrap_and_enforce_without_candidate() -> None:
    entry = replace(_route(65_536), candidate=None)
    entries = [(OPENKODO, entry)]
    off = build_snapshot(1, "off", entries)
    assert resolve_model_sizing(off, OPENKODO) == AttemptSizing(
        1, "off", entry.legacy, None
    )
    enforce = build_snapshot(2, "enforce", entries)
    with pytest.raises(ValueError, match="^missing_candidate_for_enforce:"):
        resolve_model_sizing(enforce, OPENKODO)


def test_slot_rss_exact() -> None:
    byte_caps = ByteCaps(
        FrameCaps(33 * MIB, 128 * MIB),
        OutputCaps(128 * MIB, 128 * MIB, 128 * MIB),
        BodyCaps(33 * MIB, 128 * MIB),
    )
    assert sum(_values(byte_caps)) == 706 * MIB
    assert compute_slot_rss_bytes(byte_caps, MEMORY) == 2_859_991_040
    assert compute_slot_rss_bytes(_uniform_caps(1), MemoryProfile(0, 1, 1250)) == 9
