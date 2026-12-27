# pyright: strict
"""Бенчмарк горячего разрешения 10 000 маршрутов и проверка worst-case RSS."""

from __future__ import annotations

import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.model_sizing import (  # noqa: E402
    BodyCaps, ByteCaps, FrameCaps, LimitFact, MemoryProfile, ModelCapabilities,
    OutputCaps, RetentionEnvelope, RouteKey, RouteSizing, SizingSnapshot, TokenPolicy,
    TransportProfile, WireEnvelope, build_model_sizing, build_snapshot,
    compute_slot_rss_bytes, resolve_model_sizing,
)
from core.sizing_reservation import HostMemoryBudget, SizingReservationLedger  # noqa: E402
from core.sizing_snapshot import build_legacy_decision  # noqa: E402

MIB, GIB = 1024**2, 1024**3
ENTRIES_COUNT = 10_000
WARMUP_LOOKUPS = 1_000
MEASURED_LOOKUPS = 10_000
P99_BUDGET_MS = 0.2


def _build_10k_snapshot() -> tuple[SizingSnapshot, list[RouteKey]]:
    policy = TokenPolicy(128_000, 32_000, 16_384)
    memory = MemoryProfile(64 * MIB, 3, 1250)
    transport = TransportProfile(
        WireEnvelope(8_000, 256_000, 0, 0),
        RetentionEnvelope(0, 1000, 0),
        ByteCaps(FrameCaps(4 * MIB, 4 * MIB), OutputCaps(8 * MIB, 16 * MIB, 16 * MIB), BodyCaps(4 * MIB, 16 * MIB)),
        ByteCaps(FrameCaps(64 * MIB, 256 * MIB), OutputCaps(256 * MIB, 256 * MIB, 256 * MIB), BodyCaps(64 * MIB, 256 * MIB)),
    )
    legacy, unknown = build_legacy_decision(), LimitFact(None, "unknown")
    pool = [
        RouteSizing(
            legacy,
            build_model_sizing(
                ModelCapabilities(LimitFact(ctx, "verified"), LimitFact(out, "provisional"), unknown, 10_000, "omit"),
                transport, policy, memory,
            ),
        )
        for ctx, out in ((200_000, 32_000), (1_000_000, 65_536), (1_000_000, 384_000), (4_194_304, 512_000))
    ]
    keys: list[RouteKey] = [(f"backend-{idx % 50}", f"model-{idx:05d}") for idx in range(ENTRIES_COUNT)]
    return build_snapshot(1, "enforce", [(k, pool[i % len(pool)]) for i, k in enumerate(keys)]), keys


def run_lookup_benchmark() -> tuple[float, float, float]:
    snapshot, keys = _build_10k_snapshot()
    assert len(snapshot.routes) == ENTRIES_COUNT
    for i in range(WARMUP_LOOKUPS):
        assert resolve_model_sizing(snapshot, keys[i]) is not None

    samples_ns: list[int] = []
    perf = time.perf_counter_ns
    for i in range(MEASURED_LOOKUPS):
        key = keys[i]
        t0 = perf()
        res = resolve_model_sizing(snapshot, key)
        t1 = perf()
        assert res is not None
        samples_ns.append(t1 - t0)

    samples_ns.sort()
    n = len(samples_ns)
    p50_ms = samples_ns[int(0.50 * (n - 1))] / 1_000_000.0
    p95_ms = samples_ns[int(0.95 * (n - 1))] / 1_000_000.0
    p99_ms = samples_ns[int(0.99 * (n - 1))] / 1_000_000.0
    print(f"resolve_model_sizing (10k entries, 10k warm): p50={p50_ms:.5f} ms p95={p95_ms:.5f} ms p99={p99_ms:.5f} ms")
    return p50_ms, p95_ms, p99_ms


def check_worst_case_rss_math() -> int:
    worst_caps = ByteCaps(
        FrameCaps(33 * MIB, 128 * MIB),
        OutputCaps(128 * MIB, 128 * MIB, 128 * MIB),
        BodyCaps(33 * MIB, 128 * MIB),
    )
    memory = MemoryProfile(base_rss_bytes=64 * MIB, copy_factor=3, margin_milli=1250)
    policy = TokenPolicy(128_000, 32_000, 16_384)
    transport = TransportProfile(
        WireEnvelope(8_000, 256_000, 0, 0),
        RetentionEnvelope(0, 1000, 0),
        worst_caps,
        ByteCaps(FrameCaps(64 * MIB, 256 * MIB), OutputCaps(256 * MIB, 256 * MIB, 256 * MIB), BodyCaps(64 * MIB, 256 * MIB)),
    )
    decision = build_model_sizing(
        ModelCapabilities(LimitFact(4_194_304, "verified"), LimitFact(512_000, "provisional"), LimitFact(None, "unknown"), 10_000, "omit"),
        transport, policy, memory,
    )
    assert decision.bytes == worst_caps
    assert 2 * 33 * MIB + 5 * 128 * MIB == 706 * MIB
    slot_rss = compute_slot_rss_bytes(worst_caps, memory)
    assert decision.slot_rss_bytes == slot_rss == int(2727.50 * MIB) == 2_859_991_040

    budget_14 = HostMemoryBudget(mem_limit_bytes=14 * GIB, mem_shared_bytes=256 * MIB, rss_budget_milli=800)
    assert 4 * slot_rss + 256 * MIB <= (14 * GIB * 800) // 1000
    assert SizingReservationLedger(budget_14).admissible_concurrency(slot_rss) == 4

    budget_4 = HostMemoryBudget(mem_limit_bytes=4 * GIB, mem_shared_bytes=256 * MIB, rss_budget_milli=800)
    assert SizingReservationLedger(budget_4).admissible_concurrency(slot_rss) == 1
    return slot_rss


def test_resolve_model_sizing_10k_benchmark() -> None:
    p50_ms, p95_ms, p99_ms = run_lookup_benchmark()
    assert p50_ms <= p95_ms <= p99_ms <= P99_BUDGET_MS


def test_worst_case_rss_admission_math() -> None:
    assert check_worst_case_rss_math() == 2_859_991_040


if __name__ == "__main__":
    _, _, p99 = run_lookup_benchmark()
    assert p99 <= P99_BUDGET_MS, f"p99 {p99:.5f} ms exceeds {P99_BUDGET_MS} ms"
    rss = check_worst_case_rss_math()
    print(f"worst-case RSS: {rss / MIB:.2f} MiB/slot ({rss} B), 14GiB->W=4, 4GiB->W=1 OK")
