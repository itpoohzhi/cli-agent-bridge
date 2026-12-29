"""Unit and adversarial tests for resident reason chains and the metrics ring."""

from __future__ import annotations

import ast
import json
import math
from pathlib import Path

import pytest

import core.bridge_native_event_audit as audit_module
from core.agy_turn_policy import RESIDENT_CHUNKING_HARD_DISABLED
from core.stdio_resident.load_metrics_ring import LoadMetricsRing, TurnMetricSample
from core.stdio_resident.resident_reason_chain import (
    build_frame_reason_chain,
    classify_empty_turn_reason,
    classify_release_retire_reason,
    is_chunking_allowed,
)

CORE_ROOT = Path(audit_module.__file__).resolve().parent
BANNED_IMPORTS = {"adapters", "bridges", "subprocess"}
PURE_L1_MODULES = (
    "turn_outcome_contract",
    "tool_call_safe_verifier",
    "bridge_native_event_audit",
    "resident_reason_chain",
    "load_metrics_ring",
    "standby_lease_fsm",
)


def _percentile(snapshot: object, subject: str, rank: str) -> float:
    """Read the single public snapshot attribute naming both subject and rank."""
    names = [
        name
        for name in dir(snapshot)
        if not name.startswith("_") and subject in name and rank in name
    ]
    assert len(names) == 1, f"expected one {subject}/{rank} field, got {names}"
    return getattr(snapshot, names[0])


def _imported_segments(source: str) -> set[str]:
    """Collect every dotted segment imported anywhere, including lazy imports."""
    segments: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                segments.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            segments.update((node.module or "").split("."))
            segments.update(alias.name for alias in node.names)
    return segments


def test_chunking_guard_is_hard_off() -> None:
    assert RESIDENT_CHUNKING_HARD_DISABLED is True
    assert is_chunking_allowed() is False
    assert is_chunking_allowed(True) is False


def test_frame_oversize_keeps_primary_and_records_secondary() -> None:
    chain = build_frame_reason_chain(
        "frame_oversize", hidden_prompt_rewritten=True, chunking_requested=True
    )
    assert chain.primary == "frame_oversize"
    assert "prompt_rewritten" in chain.secondary
    assert "chunking_hard_guard_off" in chain.secondary
    assert chain.chunking_allowed is False
    assert chain.outcome_kind == "infra_error"


def test_frame_chain_does_not_invent_secondary_reasons() -> None:
    chain = build_frame_reason_chain("frame_oversize")
    assert chain.primary == "frame_oversize"
    assert "prompt_rewritten" not in chain.secondary
    assert "chunking_hard_guard_off" not in chain.secondary
    assert chain.chunking_allowed is False


@pytest.mark.parametrize(
    ("text", "reasoning", "calls", "expected"),
    [
        pytest.param("", "", 0, ("empty_output", "empty"), id="empty"),
        pytest.param(
            "", "pondering", 0, ("thinking_only_output", "thinking_only"), id="thinking"
        ),
        pytest.param("answer", "", 0, ("ok", "ok"), id="text"),
        pytest.param("", "", 1, ("ok", "ok"), id="call"),
        pytest.param("", "pondering", 1, ("ok", "ok"), id="thinking_and_call"),
    ],
)
def test_empty_turn_classification(
    text: str, reasoning: str, calls: int, expected: tuple[str, str]
) -> None:
    chain = classify_empty_turn_reason(
        text=text, reasoning=reasoning, tool_calls_count=calls, has_checkpoint=True
    )
    assert (chain.primary, chain.outcome_kind) == expected


def test_release_retire_does_not_mask_thinking_only() -> None:
    chain = classify_release_retire_reason(
        has_checkpoint=False, text="", reasoning="pondering", tool_calls_count=0
    )
    assert chain.primary == "thinking_only_output"
    assert "release_retire" in chain.secondary


def test_ring_window_is_bounded() -> None:
    ring = LoadMetricsRing(capacity=16)
    for value in range(1, 101):
        ring.record(TurnMetricSample(wall_ms=value * 10.0, visible_ttft_ms=float(value)))
    snapshot = ring.snapshot()
    assert ring.capacity == 16
    assert ring.total_recorded == 100
    assert snapshot.sample_count == 16
    assert snapshot.total_recorded == 100
    # Only samples 85..100 survive: ranks ceil(0.50*16)=8 and ceil(0.95*16)=16.
    assert _percentile(snapshot, "wall", "p50") == pytest.approx(920.0)
    assert _percentile(snapshot, "wall", "p95") == pytest.approx(1000.0)
    assert _percentile(snapshot, "ttft", "p50") == pytest.approx(92.0)
    assert _percentile(snapshot, "ttft", "p95") == pytest.approx(100.0)


def test_percentiles_use_nearest_rank_on_unsorted_input() -> None:
    ring = LoadMetricsRing(capacity=32)
    for value in range(20, 0, -1):
        ring.record(TurnMetricSample(wall_ms=value * 10.0, visible_ttft_ms=float(value)))
    snapshot = ring.snapshot()
    assert _percentile(snapshot, "wall", "p50") == pytest.approx(100.0)
    assert _percentile(snapshot, "wall", "p95") == pytest.approx(190.0)
    assert _percentile(snapshot, "ttft", "p50") == pytest.approx(10.0)
    assert _percentile(snapshot, "ttft", "p95") == pytest.approx(19.0)


def test_missing_ttft_is_excluded_from_percentiles() -> None:
    ring = LoadMetricsRing(capacity=16)
    for _ in range(9):
        ring.record(TurnMetricSample(wall_ms=100.0))
    ring.record(TurnMetricSample(wall_ms=100.0, visible_ttft_ms=40.0))
    snapshot = ring.snapshot()
    assert snapshot.sample_count == 10
    assert _percentile(snapshot, "ttft", "p50") == pytest.approx(40.0)
    assert _percentile(snapshot, "ttft", "p95") == pytest.approx(40.0)


def test_standby_rate_and_resource_maxima() -> None:
    ring = LoadMetricsRing(capacity=16)
    for index in range(16):
        ring.record(
            TurnMetricSample(
                wall_ms=10.0,
                standby_hit=index < 4,
                rss_mb=200.0 - index,
                pid_count=index + 1,
                fd_count=50 if index == 7 else 20,
            )
        )
    snapshot = ring.snapshot()
    assert snapshot.standby_hit_rate == pytest.approx(0.25)
    assert snapshot.max_rss_mb == pytest.approx(200.0)
    assert snapshot.max_pid_count == 16
    assert snapshot.max_fd_count == 50


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, -5.0])
def test_invalid_numbers_never_poison_snapshot(bad: float) -> None:
    ring = LoadMetricsRing(capacity=16)
    ring.record(
        TurnMetricSample(
            wall_ms=bad, visible_ttft_ms=bad, rss_mb=bad, pid_count=-1, fd_count=-1
        )
    )
    ring.record(TurnMetricSample(wall_ms=10.0, visible_ttft_ms=5.0, rss_mb=64.0))
    fields = ring.snapshot().to_log_fields()
    numbers = [value for value in fields.values() if isinstance(value, (int, float))]
    assert numbers
    assert all(math.isfinite(value) and value >= 0 for value in numbers)


def test_empty_ring_snapshot_is_safe() -> None:
    snapshot = LoadMetricsRing(capacity=16).snapshot()
    assert snapshot.sample_count == 0
    assert snapshot.total_recorded == 0
    json.dumps(snapshot.to_log_fields(), allow_nan=False)


def test_log_fields_are_aggregate_only() -> None:
    ring = LoadMetricsRing(capacity=16)
    ring.record(TurnMetricSample(wall_ms=10.0, visible_ttft_ms=5.0, standby_hit=True))
    fields = ring.snapshot().to_log_fields()
    assert fields["sample_count"] == 1
    forbidden = {"text", "prompt", "reasoning", "messages", "samples", "stderr", "env"}
    assert not forbidden & set(fields)
    json.dumps(fields, allow_nan=False)


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess",
        "from adapters.agy import runner",
        "from core import bridges",
        "def lazy():\n    import adapters.agy",
    ],
)
def test_boundary_checker_detects_violations(source: str) -> None:
    assert _imported_segments(source) & BANNED_IMPORTS


@pytest.mark.parametrize("module_name", PURE_L1_MODULES)
def test_pure_l1_modules_respect_layer_boundary(module_name: str) -> None:
    matches = list(CORE_ROOT.rglob(f"{module_name}.py"))
    assert len(matches) == 1, f"expected one {module_name}.py, got {matches}"
    imported = _imported_segments(matches[0].read_text(encoding="utf-8"))
    assert not imported & BANNED_IMPORTS
