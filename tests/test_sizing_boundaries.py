# pyright: strict
"""Граничные проверки байтовых размерностей, порогов и инвариантов sizing-слоя."""

from __future__ import annotations

import io
import subprocess
from dataclasses import replace
from typing import cast

import pytest

from adapters.passthrough_adapter import PassthroughLimits, ProcessBudget
from core.model_sizing import (
    AttemptSizing, BodyCaps, ByteCaps, FrameCaps, LimitFact, MemoryProfile, Mode,
    ModelCapabilities, OutputCaps, RetentionEnvelope, RouteKey, RouteSizing, SizingDecision,
    TokenPolicy, TransportProfile, WireEnvelope, build_model_sizing, build_snapshot, resolve_model_sizing,
)
from core.sizing_reservation import HostMemoryBudget, SizingReservationLedger
from core.sizing_snapshot import SizingSnapshotStore, build_legacy_decision, build_snapshot_from_fleet
from core.stdio_resident.full_write import StdioWriteError
from core.stdio_resident.process_io import (
    DEFAULT_FRAME_MAX_BYTES, DEFAULT_STDERR_RING_BYTES, DEFAULT_STDOUT_QUEUE_BYTES,
    ResidentProcessHandle,
    _resolve_bounds,  # pyright: ignore[reportPrivateUsage]
    _sizing_limits,  # pyright: ignore[reportPrivateUsage]
    _stdin_limit,  # pyright: ignore[reportPrivateUsage]
)
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.turn_stream import (
    DEFAULT_AGGREGATE_OUTPUT_BYTES, AggregateOutputLimitError, TurnStreamAssembler,
)

MIB, GIB = 1024**2, 1024**3
DIMS = ("stdin_frame", "stdout_frame", "stdout_queue", "aggregate_output", "accumulator", "http_request", "http_response")
OPENKODO: RouteKey = ("openkodo", "deepseek-v4.1-flash")
OPENCODE_GO: RouteKey = ("opencode-go", "deepseek-v4.1-flash")
POLICY = TokenPolicy(128_000, 32_000, 16_384)
MEMORY = MemoryProfile(64 * MIB, 3, 1250)
UNKNOWN = LimitFact(None, "unknown")


def _caps(ctx: int, out: int) -> ModelCapabilities:
    return ModelCapabilities(LimitFact(ctx, "verified"), LimitFact(out, "provisional"), UNKNOWN, 10_000, "omit")


def _transport(ceiling: ByteCaps | None = None) -> TransportProfile:
    hi = ByteCaps(FrameCaps(64 * MIB, 256 * MIB), OutputCaps(256 * MIB, 256 * MIB, 256 * MIB), BodyCaps(64 * MIB, 256 * MIB))
    fl = ByteCaps(FrameCaps(4 * MIB, 4 * MIB), OutputCaps(8 * MIB, 16 * MIB, 16 * MIB), BodyCaps(4 * MIB, 16 * MIB))
    return TransportProfile(WireEnvelope(8_000, 256_000, 0, 0), RetentionEnvelope(0, 1000, 0), fl, ceiling or hi)


def _byte_tuple(bc: ByteCaps) -> tuple[int, ...]:
    return (
        bc.frame_max_bytes.stdin, bc.frame_max_bytes.stdout,
        bc.output.stdout_queue_bytes, bc.output.aggregate_output_bytes, bc.output.accumulator_bytes,
        bc.http_body.request, bc.http_body.response,
    )


def _from_tuple(vals: tuple[int, ...]) -> ByteCaps:
    si, so, sq, agg, acc, req, resp = vals
    return ByteCaps(FrameCaps(si, so), OutputCaps(sq, agg, acc), BodyCaps(req, resp))


class _DummyProc:
    def __init__(self) -> None:
        self.pid: int = 99_999
        self.stdin: io.BytesIO = io.BytesIO()
        self.stdout: io.BytesIO = io.BytesIO()
        self.stderr: io.BytesIO = io.BytesIO()
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode


def _handle(sizing: object, **limits: int) -> ResidentProcessHandle:
    return ResidentProcessHandle(cast(subprocess.Popen[bytes], cast(object, _DummyProc())), sizing_decision=sizing, **limits)


@pytest.mark.parametrize(("idx", "dim"), list(enumerate(DIMS)))
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_all_seven_dimensions_ceiling_boundaries(idx: int, dim: str, offset: int) -> None:
    base = build_model_sizing(_caps(4_194_304, 512_000), _transport(), POLICY, MEMORY)
    needs = _byte_tuple(base.bytes)
    ceilings = list(_byte_tuple(_transport().hard_ceiling))
    ceilings[idx] = needs[idx] + offset
    prof = _transport(ceiling=_from_tuple(tuple(ceilings)))
    if offset < 0:
        with pytest.raises(ValueError, match=f"^ceiling_below_need:{dim}:need={needs[idx]}:ceiling={needs[idx] - 1}$"):
            build_model_sizing(_caps(4_194_304, 512_000), prof, POLICY, MEMORY)
    else:
        assert _byte_tuple(build_model_sizing(_caps(4_194_304, 512_000), prof, POLICY, MEMORY).bytes) == needs


def test_runtime_exact_boundaries_across_all_seven_dimensions() -> None:
    bc = ByteCaps(FrameCaps(128, 160), OutputCaps(192, 224, 256), BodyCaps(288, 320))
    att = AttemptSizing(1, "enforce", SizingDecision(build_legacy_decision().tokens, bc, "omit", 1024, None), None)

    # 1. stdin_frame: explicit limit - 1, limit, limit + 1; sizing keeps legacy attachment budget floor
    legacy_stdin = _stdin_limit({}, {})
    assert _stdin_limit({}, _sizing_limits(att)) == max(128, legacy_stdin)
    h_in = _handle(att, stdin_max_bytes=128)
    h_in.write(b"a" * 127)
    h_in.write(b"a" * 128)
    with pytest.raises(StdioWriteError, match="stdin write limit"):
        h_in.write(b"a" * 129)

    # 2. stdout_frame: limit - 1, limit, limit + 1
    _handle(att)._consume_stdout_chunk(bytearray(), b"b" * 159 + b"\n", 0)  # pyright: ignore[reportPrivateUsage]
    _handle(att)._consume_stdout_chunk(bytearray(), b"b" * 160 + b"\n", 0)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RuntimeError, match="output_limit_exceeded"):
        _handle(att)._consume_stdout_chunk(bytearray(), b"b" * 161 + b"\n", 0)  # pyright: ignore[reportPrivateUsage]

    # 3. stdout_queue: limit - 1, limit, limit + 1
    _handle(att)._emit_stdout_line(b"c" * 191, 0)  # pyright: ignore[reportPrivateUsage]
    _handle(att)._emit_stdout_line(b"c" * 192, 0)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RuntimeError, match="stdout_queue_limit_exceeded"):
        _handle(att)._emit_stdout_line(b"c" * 193, 0)  # pyright: ignore[reportPrivateUsage]

    # 4. aggregate_output: limit - 1, limit, limit + 1
    assert TurnStreamAssembler(sizing_decision=att).process_chunk(DecodedChunk(text="d" * 223)).content == "d" * 223
    asm_eq = TurnStreamAssembler(sizing_decision=att)
    asm_eq.process_chunk(DecodedChunk(text="d" * 224))
    assert asm_eq.aggregate_bytes == 224
    with pytest.raises(AggregateOutputLimitError) as err:
        asm_eq.process_chunk(DecodedChunk(text="x"))
    assert (err.value.limit_bytes, err.value.total_bytes) == (224, 225)

    # 5-7. accumulator, http_request, http_response: exact bounds
    pl = PassthroughLimits.from_env({}, sizing_decision=att)
    assert pl.accumulator_max_bytes == 256 and pl.max_body_bytes == 320
    assert att.applied.bytes.http_body.request == 288
    budget = ProcessBudget(pl.accumulator_max_bytes)
    assert budget.reserve(255) is True
    budget.release(255)
    assert budget.reserve(256) is True and budget.reserve(1) is False


def test_assembler_accepts_125_mib_without_legacy_16_mib_clamping() -> None:
    savant = build_model_sizing(_caps(4_194_304, 512_000), _transport(), POLICY, MEMORY)
    assert savant.bytes.output.aggregate_output_bytes == 125 * MIB
    enforce = AttemptSizing(1, "enforce", savant, None)
    shadow = AttemptSizing(1, "shadow", build_legacy_decision(), savant)

    assert TurnStreamAssembler(sizing_decision=shadow).aggregate_output_bytes == DEFAULT_AGGREGATE_OUTPUT_BYTES
    asm = TurnStreamAssembler(sizing_decision=enforce)
    assert asm.aggregate_output_bytes == 125 * MIB
    block = "a" * MIB
    for _ in range(125):
        asm.process_chunk(DecodedChunk(text=block))
    assert asm.aggregate_bytes == 125 * MIB
    with pytest.raises(AggregateOutputLimitError) as exc:
        asm.process_chunk(DecodedChunk(text="z"))
    assert (exc.value.limit_bytes, exc.value.total_bytes) == (125 * MIB, 125 * MIB + 1)


def test_resident_handle_and_resolve_bounds_above_4_mib_without_clamping() -> None:
    savant = build_model_sizing(_caps(4_194_304, 512_000), _transport(), POLICY, MEMORY)
    enforce = AttemptSizing(2, "enforce", savant, None)
    shadow = AttemptSizing(2, "shadow", build_legacy_decision(), savant)

    sized = _sizing_limits(enforce)
    expected_stdin = max(savant.bytes.frame_max_bytes.stdin, _stdin_limit({}, {}))
    assert _resolve_bounds(None, {}, sized) == (125 * MIB, 125 * MIB, DEFAULT_STDERR_RING_BYTES)
    assert _stdin_limit({}, sized) == expected_stdin > 4 * MIB
    assert _resolve_bounds(None, {}, _sizing_limits(shadow)) == (
        DEFAULT_FRAME_MAX_BYTES, DEFAULT_STDOUT_QUEUE_BYTES, DEFAULT_STDERR_RING_BYTES,
    )

    h = _handle(enforce)
    assert h.frame_max_bytes == 125 * MIB > 4 * MIB
    assert h.stdout_queue_max_bytes == 125 * MIB > 4 * MIB
    assert h._stdin_max_bytes == expected_stdin > 4 * MIB  # pyright: ignore[reportPrivateUsage]
    h.write(b"x" * (4 * MIB + 1))


def test_reservation_ledger_exception_release_and_cross_generation_4gib() -> None:
    budget = HostMemoryBudget(mem_limit_bytes=4 * GIB, mem_shared_bytes=256 * MIB, rss_budget_milli=800)
    ledger = SizingReservationLedger(budget)
    old_rss = 2_859_991_040  # 2727.50 MiB
    rem = budget.usable_bytes - old_rss

    g1 = ledger.try_reserve(generation=1, slot_rss_bytes=old_rss)
    assert g1 is not None and ledger.try_reserve(generation=2, slot_rss_bytes=rem + 1) is None
    with pytest.raises(RuntimeError, match="boom"):
        with g1:
            g2_exact = ledger.try_reserve(generation=2, slot_rss_bytes=rem)
            assert g2_exact is not None
            assert ledger.reserved_bytes + budget.mem_shared_bytes <= (4 * GIB * 800) // 1000
            g2_exact.release()
            raise RuntimeError("boom")
    assert g1.released and ledger.reserved_bytes == 0 and ledger.active_slots == 0
    g2_after = ledger.try_reserve(generation=2, slot_rss_bytes=1500 * MIB)
    assert g2_after is not None
    g2_after.release()


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
def test_order_reversal_identical_decisions_openkodo_vs_opencode_go(mode: Mode) -> None:
    legacy = build_legacy_decision()
    c_kodo = build_model_sizing(_caps(1_000_000, 65_536), _transport(), POLICY, MEMORY)
    c_go = build_model_sizing(_caps(1_000_000, 384_000), _transport(), POLICY, MEMORY)
    ab = [(OPENKODO, RouteSizing(legacy, c_kodo)), (OPENCODE_GO, RouteSizing(legacy, c_go))]
    s_ab, s_ba = build_snapshot(1, mode, ab), build_snapshot(1, mode, reversed(ab))
    assert s_ab == s_ba
    for key in (OPENKODO, OPENCODE_GO):
        assert resolve_model_sizing(s_ab, key) == resolve_model_sizing(s_ba, key)

    rows = [
        {"backend": "openkodo", "id": "deepseek-v4.1-flash", "context_window": 1_000_000, "max_tokens": 65_536},
        {"backend": "opencode-go", "id": "deepseek-v4.1-flash", "context_window": 1_000_000, "max_tokens": 384_000},
    ]
    st_ab = SizingSnapshotStore(build_snapshot_from_fleet({"models": rows}, 1, {}, {"BRIDGE_MODEL_SIZING_MODE": mode}))
    st_ba = SizingSnapshotStore(build_snapshot_from_fleet({"models": rows[::-1]}, 1, {}, {"BRIDGE_MODEL_SIZING_MODE": mode}))
    for key in (OPENKODO, OPENCODE_GO):
        assert st_ab.resolve(key) == st_ba.resolve(key)
    if mode == "enforce":
        assert st_ab.resolve(OPENKODO).applied.tokens.max_output_tokens == 65_536
        assert st_ab.resolve(OPENCODE_GO).applied.tokens.max_output_tokens == 384_000
    assert replace(c_kodo).tokens.max_output_tokens != c_go.tokens.max_output_tokens


def test_process_budget_scoped_limit_restores_and_handles_overlap_and_errors() -> None:
    budget = ProcessBudget(100)
    assert budget.reserve(101) is False
    c1, c2 = budget.scoped_limit(500), budget.scoped_limit(300)
    c1.__enter__()
    assert budget.reserve(500) is True and budget.reserve(1) is False
    budget.release(500)
    c2.__enter__()
    c1.__exit__(None, None, None)
    assert budget.reserve(300) is True and budget.reserve(1) is False
    budget.release(300)
    c2.__exit__(None, None, None)
    assert budget.reserve(101) is False and budget.reserve(100) is True
    budget.release(100)
    with pytest.raises(RuntimeError, match="boom"):
        with budget.scoped_limit(400):
            assert budget.reserve(400) is True
            budget.release(400)
            raise RuntimeError("boom")
    assert budget.reserve(101) is False
    budget.ensure_limit(200)
    with budget.scoped_limit(400):
        assert budget.reserve(400) is True
        budget.release(400)
    assert budget.reserve(200) is True and budget.reserve(1) is False
