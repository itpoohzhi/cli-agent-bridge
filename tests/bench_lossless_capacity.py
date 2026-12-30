# pyright: strict
"""Детерминированный zero-network бенчмарк квалификации lossless-ёмкости (W3C)."""

from __future__ import annotations

import argparse
import json
import math
import resource
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.lossless_chunker import encode_user_ndjson_frame, iter_ndjson_frames  # noqa: E402
from core.lossless_contracts import DEFAULT_SAFE_FRAME_BYTES  # noqa: E402
from core.lossless_frame_plan import estimate_ndjson_frame_plan  # noqa: E402
from core.lossless_transfer_runtime import LosslessTransferCoordinator  # noqa: E402
from core.lossless_transport_state import (  # noqa: E402
    DEFAULT_CHUNK_ACK_TIMEOUT_S,
    PER_CHUNK_ACK_BUDGET_S,
    TransferPhase,
    compute_max_working_buffer_bytes,
    compute_transport_upper_bound_s,
)

SCHEMA_ID: Final[str] = "lossless-capacity-bench/1"
TIERS: Final[tuple[int, ...]] = (16, 32, 64)
PRODUCTION_QUALIFIED_TIERS: Final[frozenset[int]] = frozenset((16, 32))
DEFAULT_ITERATIONS: Final[int] = 10
_SEED_PHRASE: Final[str] = 'bench-ascii-Привет мир-"quoted"\\path\tline\n'


@dataclass(frozen=True, slots=True)
class TierResult:
    """Метрики одного уровня квалификации max_chunks."""

    max_chunks: int
    raw_bytes: int
    total_frames: int
    safe_frame_bytes: int
    plan_p50_ms: float
    plan_p95_ms: float
    plan_p99_ms: float
    loop_p50_ms: float
    loop_p95_ms: float
    rss_peak_kb: int
    max_working_buffer_bytes: int
    blocked_write_cancelled: bool
    upper_bound_timeout_s: float
    production_qualified: bool
    qualification: str


def _rss_peak_kb() -> int:
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(raw // 1024) if sys.platform == "darwin" else int(raw)


def _percentile_ms(samples_ns: Sequence[int], quantile: float) -> float:
    if not samples_ns:
        raise ValueError("samples_ns must not be empty")
    ordered = sorted(samples_ns)
    idx = min(len(ordered) - 1, max(0, math.ceil(quantile * len(ordered)) - 1))
    return round(ordered[idx] / 1_000_000.0, 4)


def build_synthetic_prompt(max_chunks: int, safe_frame_bytes: int) -> str:
    """Строит детерминированный UTF-8 промпт ровно на max_chunks NDJSON-кадров."""
    if max_chunks < 1:
        raise ValueError("max_chunks must be >= 1")
    overhead = len(encode_user_ndjson_frame(""))
    budget = safe_frame_bytes - overhead
    unit_cost = len(encode_user_ndjson_frame(_SEED_PHRASE)) - overhead
    if budget < unit_cost:
        raise ValueError("safe_frame_bytes too small for synthetic seed phrase")
    repeats, remainder = divmod(budget, unit_cost)
    frame_body = _SEED_PHRASE * repeats + "a" * remainder
    if len(encode_user_ndjson_frame(frame_body)) != safe_frame_bytes:
        raise AssertionError("synthetic frame body did not fill safe_frame_bytes")
    return frame_body * max_chunks


def _measure_plan_ns(prompt: str, max_chunks: int, safe_frame_bytes: int, iterations: int) -> tuple[int, int, list[int]]:
    samples_ns: list[int] = []
    raw_bytes = total_frames = 0
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        plan = estimate_ndjson_frame_plan(
            prompt, safe_frame_bytes=safe_frame_bytes, max_chunks=max_chunks,
            single_frame_encoder=encode_user_ndjson_frame,
        )
        samples_ns.append(time.perf_counter_ns() - t0)
        if plan.exceeds_limit or plan.total_frames != max_chunks:
            raise AssertionError(f"expected {max_chunks} frames, got {plan.total_frames}")
        raw_bytes, total_frames = plan.raw_utf8_bytes, plan.total_frames
    return raw_bytes, total_frames, samples_ns


def _measure_loop_ns(coordinator: LosslessTransferCoordinator, frames: Sequence[bytes], safe_frame_bytes: int, iterations: int) -> list[int]:
    samples_ns: list[int] = []
    for _ in range(iterations):
        in_flight = 0
        def write_frame(data: bytes) -> int:
            nonlocal in_flight
            if len(data) > safe_frame_bytes or in_flight != 0:
                raise AssertionError("frame size or outstanding ACK invariant violated")
            in_flight = 1
            return len(data)
        def await_ack(_idx: int, _timeout_s: float) -> float:
            nonlocal in_flight
            if in_flight != 1:
                raise AssertionError("await_ack invoked without in-flight frame")
            in_flight = 0
            return 0.0
        t0 = time.perf_counter_ns()
        snap = coordinator.run_bounded_frame_loop(
            frames, safe_frame_bytes=safe_frame_bytes, write_frame=write_frame, await_ack=await_ack
        )
        samples_ns.append(time.perf_counter_ns() - t0)
        if snap.phase is not TransferPhase.COMPLETED or in_flight != 0:
            raise AssertionError(f"expected COMPLETED phase, got {snap.phase!r}")
    return samples_ns


def _verify_blocked_write_cancel(coordinator: LosslessTransferCoordinator, frame: bytes, safe_frame_bytes: int) -> bool:
    cancelled = ack_called = False
    def write_and_cancel(data: bytes) -> int:
        nonlocal cancelled
        cancelled = True
        return len(data)
    def forbid_ack(_idx: int, _timeout_s: float) -> float:
        nonlocal ack_called
        ack_called = True
        return 0.0
    snap = coordinator.run_bounded_frame_loop(
        [frame], safe_frame_bytes=safe_frame_bytes,
        write_frame=write_and_cancel, await_ack=forbid_ack, is_cancelled=lambda: cancelled,
    )
    return snap.phase is TransferPhase.ABORTED and not ack_called


def benchmark_tier(max_chunks: int, *, safe_frame_bytes: int = DEFAULT_SAFE_FRAME_BYTES, iterations: int = DEFAULT_ITERATIONS) -> TierResult:
    """Выполняет полный замер одного уровня max_chunks."""
    prompt = build_synthetic_prompt(max_chunks, safe_frame_bytes)
    raw_bytes, total_frames, plan_ns = _measure_plan_ns(prompt, max_chunks, safe_frame_bytes, iterations)
    frames = [f.ndjson_bytes for f in iter_ndjson_frames(prompt, safe_frame_bytes=safe_frame_bytes, max_chunks=max_chunks)]
    if len(frames) != max_chunks:
        raise AssertionError(f"expected {max_chunks} materialized frames, got {len(frames)}")
    coordinator = LosslessTransferCoordinator()
    loop_ns = _measure_loop_ns(coordinator, frames, safe_frame_bytes, iterations)
    cancelled_ok = _verify_blocked_write_cancel(coordinator, frames[0], safe_frame_bytes)
    qualified = max_chunks in PRODUCTION_QUALIFIED_TIERS
    timeout_s = compute_transport_upper_bound_s(max_chunks, per_chunk_s=PER_CHUNK_ACK_BUDGET_S, ack_timeout_s=DEFAULT_CHUNK_ACK_TIMEOUT_S)
    return TierResult(
        max_chunks, raw_bytes, total_frames, safe_frame_bytes,
        _percentile_ms(plan_ns, 0.50), _percentile_ms(plan_ns, 0.95), _percentile_ms(plan_ns, 0.99),
        _percentile_ms(loop_ns, 0.50), _percentile_ms(loop_ns, 0.95), _rss_peak_kb(),
        compute_max_working_buffer_bytes(safe_frame_bytes), cancelled_ok, timeout_s,
        qualified, "production" if qualified else "lab_only",
    )


def run_benchmark(tiers: Sequence[int] = TIERS, *, safe_frame_bytes: int = DEFAULT_SAFE_FRAME_BYTES, iterations: int = DEFAULT_ITERATIONS) -> tuple[TierResult, ...]:
    """Запускает бенчмарк по всем заданным уровням max_chunks."""
    return tuple(benchmark_tier(t, safe_frame_bytes=safe_frame_bytes, iterations=iterations) for t in tiers)


def build_report(results: Sequence[TierResult], safe_frame_bytes: int, iterations: int) -> dict[str, object]:
    """Собирает сериализуемый JSON-отчёт квалификации."""
    return {
        "schema": SCHEMA_ID,
        "safe_frame_bytes": safe_frame_bytes,
        "iterations": iterations,
        "platform": sys.platform,
        "tiers": [asdict(r) for r in results],
    }


def format_summary(results: Sequence[TierResult], safe_frame_bytes: int, iterations: int) -> str:
    """Формирует компактную сводку результатов для stdout."""
    head = f"schema={SCHEMA_ID} safe_frame_bytes={safe_frame_bytes} n={iterations}"
    rows = [
        f"max_chunks={r.max_chunks} frames={r.total_frames} bytes={r.raw_bytes} "
        f"plan_ms={r.plan_p50_ms:.3f}/{r.plan_p95_ms:.3f}/{r.plan_p99_ms:.3f} "
        f"loop_ms={r.loop_p50_ms:.3f}/{r.loop_p95_ms:.3f} rss_kb={r.rss_peak_kb} "
        f"buf={r.max_working_buffer_bytes} cancel={r.blocked_write_cancelled} "
        f"timeout_s={r.upper_bound_timeout_s:.0f} qual={r.qualification}"
        for r in results
    ]
    return "\n".join((head, *rows))


def main(argv: Sequence[str] | None = None) -> int:
    """CLI-точка входа квалификации lossless-ёмкости."""
    parser = argparse.ArgumentParser(description="Zero-network lossless capacity benchmark")
    parser.add_argument("--json-out", type=Path, default=None, help="Path to write JSON report")
    parser.add_argument("--iterations", type=int, default=DEFAULT_ITERATIONS, help="Iterations per tier")
    args = parser.parse_args(argv)
    if args.iterations < 1:
        parser.error("--iterations must be >= 1")
    results = run_benchmark(iterations=args.iterations)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload = build_report(results, DEFAULT_SAFE_FRAME_BYTES, args.iterations)
        args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(format_summary(results, DEFAULT_SAFE_FRAME_BYTES, args.iterations))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
