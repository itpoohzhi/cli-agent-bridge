"""W29: deterministic A/B reliability protocol and measured rollback budgets."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
import tracemalloc

import pytest

from core import turn_finalization as finalization
from core.capability_cache_policy import CapabilityCacheConfig, CapabilityEvent, CatalogScope
from core.continuity_claim_policy import ClaimAction, ClaimKey
from core.continuity_index_adapter import (
    ContinuityIndexAdapter,
    continuity_two_phase_enabled,
    honest_termination_v2_enabled,
)
from core.session_continuity import ContinuityConfig, ContinuityIndex
from core.stream_termination_fsm import (
    StreamEvent,
    StreamFsmState,
    StreamOutcomeKind,
    StreamPhase,
    TerminationPolicyConfig,
    step_stream_termination,
)

FLAGS = (
    "AGY_CAPABILITY_POLICY_V2", "AGY_HONEST_TERMINATION_V2",
    "AGY_CONTINUITY_TWO_PHASE",
)


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "bridges/agy-bridge")
    )
    for name, value in (("REJECT_THRESHOLD", "2"), ("SOFT_TTL_S", "30"),
                        ("CONFIRMED_TTL_S", "300")):
        monkeypatch.setenv("AGY_CAPABILITY_" + name, value)
    guard = import_module("agy_runtime.capability_guard")
    effort = import_module("agy_runtime.effort_reject_fallback")
    effort.clear_effort_rejections()
    try:
        yield guard, effort
    finally:
        effort.clear_effort_rejections()


def _flags(monkeypatch, enabled):
    for flag in FLAGS:
        monkeypatch.setenv(flag, str(int(enabled)))


def _terminal():
    # Non-final resolution routes partial output through the actual fallback.
    snapshot = SimpleNamespace(
        result=SimpleNamespace(rc=1, result_status=""),
        delivery=SimpleNamespace(pieces_empty=False),
    )
    ports = finalization.DonePorts(
        lambda *args: args, lambda text: None,
        lambda events: None, lambda: False,
    )
    return finalization._legacy_done(
        finalization.DoneRequest((1, "partial", None), {}, ("", "")),
        ports, snapshot, SimpleNamespace(final=False),
        finalization.DoneRuntimePorts(lambda: snapshot),
    )


def _history():
    return [
        {"role": "user", "content": "work"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "synthetic-call", "function": {"name": "tool", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "synthetic-call", "content": "ok"},
        {"role": "assistant", "content": "partial"},
    ]


def _workload(monkeypatch, runtime, enabled):
    _flags(monkeypatch, enabled)
    _, effort = runtime
    effort.clear_effort_rejections()
    poisoned = 0
    for model, origin in (("origin-model", True), ("first-reject-model", False)):
        effort.record_effort_rejection(model, "high", is_origin_error=origin)
        poisoned += effort.is_effort_rejected(model, "high")
    state, rc, *_ = _terminal()
    logs = []
    chains = iter(f"chain-{number}" for number in range(20))
    index = ContinuityIndex(
        ContinuityConfig(log_fn=logs.append), clock=lambda: 10,
        new_chain=lambda: next(chains),
    )
    first = index.resolve(_history())
    retry = index.resolve(_history())
    adapter = ContinuityIndexAdapter()
    original = adapter.claim_or_reuse(ClaimKey("turn", "retry", "a", 0), 10, "a")
    fork = adapter.claim_or_reuse(ClaimKey("turn", "retry", "b", 0), 11, "b")
    assert original.chain_id != fork.chain_id
    if enabled:
        assert first == retry and fork.action is ClaimAction.FORK_ISOLATE
    return poisoned, int(state == "done" and rc != 0), sum(
        "tombstone" in line for line in logs
    )


def _percentiles(samples, p95, p99):
    ordered = sorted(samples)
    assert ordered[(95 * len(ordered) + 99) // 100 - 1] <= p95
    assert ordered[(99 * len(ordered) + 99) // 100 - 1] <= p99


def _cache_budget(guard_type):
    guard = guard_type(CapabilityCacheConfig(enabled=True, max_entries=256))
    scopes = [CatalogScope("binary", "account", str(i), "high") for i in range(512)]
    for scope in scopes:
        guard.record_event(scope, CapabilityEvent.CLIENT_400_UNSUPPORTED, 0)
        guard.record_event(scope, CapabilityEvent.CLIENT_400_UNSUPPORTED, 1)
    assert guard.size() == 256
    samples = []
    for number in range(10000):
        started = perf_counter()
        missing = guard.is_effort_confirmed_missing(scopes[number % 512], 2)
        samples.append((perf_counter() - started) * 1000)
        assert missing is (number % 512 >= 256)
    assert guard.size() <= 256
    _percentiles(samples, 2.0, 10.0)


def _transition_budget():
    state = StreamFsmState(StreamPhase.OPEN, 0, True, True, False)
    event = StreamEvent("process_exit", 0, rc=1)
    config = TerminationPolicyConfig(enabled=True)
    adapter = ContinuityIndexAdapter()
    terminal_times, claim_times = [], []
    for number in range(1000):
        started = perf_counter()
        result = step_stream_termination(state, event, config)
        terminal_times.append((perf_counter() - started) * 1000)
        assert result.next_state.outcome is StreamOutcomeKind.ERROR
        started = perf_counter()
        claim = adapter.claim_or_reuse(ClaimKey(str(number), "retry", "fp", 0), 0, str(number))
        claim_times.append((perf_counter() - started) * 1000)
        assert claim.action is ClaimAction.CLAIM_NEW
    assert adapter.record_count() == 1000
    _percentiles(terminal_times, 1000, 5000)
    _percentiles(claim_times, 1000, 5000)


def _memory_budget(guard_type):
    tracemalloc.start()
    try:
        tuples = [(StreamPhase.OPEN, i, True, True, False) for i in range(1000)]
        tuples += [(str(i), "retry", "fp", 0, "prepared") for i in range(1024)]
        assert tracemalloc.get_traced_memory()[1] <= 1024 * 1024
        states = [StreamFsmState(StreamPhase.OPEN, i, True, True, False)
                  for i in range(1000)]
        adapter = ContinuityIndexAdapter()
        guard = guard_type(CapabilityCacheConfig(enabled=True, max_entries=256))
        for number in range(1024):
            adapter.claim_or_reuse(ClaimKey(str(number), "retry", "fp", 0), 0, str(number))
            guard.record_event(
                CatalogScope("binary", "account", str(number), "high"),
                CapabilityEvent.CLIENT_400_UNSUPPORTED, 0,
            )
        assert len(states) == 1000 and len(tuples) == 2024
        assert adapter.record_count() == 1024 and guard.size() == 256
        assert tracemalloc.get_traced_memory()[1] <= 4 * 1024 * 1024
    finally:
        tracemalloc.stop()


def _rollback(monkeypatch, runtime):
    guard_module, effort = runtime
    _flags(monkeypatch, False)
    effort.clear_effort_rejections()
    effort.record_effort_rejection("legacy", "high")
    _flags(monkeypatch, True)
    assert not effort.is_effort_rejected("legacy", "high")
    guard = guard_module.CapabilityGuard()
    scope = CatalogScope("binary", "account", "model", "high")
    guard.record_event(scope, CapabilityEvent.CLIENT_400_UNSUPPORTED, 0)
    adapter = ContinuityIndexAdapter()
    adapter.claim_or_reuse(ClaimKey("turn", "retry", "fp", 0), 0, "chain")
    chains = iter(f"rollback-{i}" for i in range(10))
    index = ContinuityIndex(clock=lambda: 0, new_chain=lambda: next(chains))
    chain = index.resolve(_history())
    records, entries, links = dict(adapter._entries), dict(guard._entries), dict(index._links)
    started = perf_counter()
    _flags(monkeypatch, False)
    assert not guard_module.capability_policy_v2_enabled()
    assert not honest_termination_v2_enabled() and not continuity_two_phase_enabled()
    assert effort.is_effort_rejected("legacy", "high") and _terminal()[:2] == ("done", 1)
    decision = guard.record_event(scope, CapabilityEvent.CLIENT_400_UNSUPPORTED, 1)
    claim = adapter.claim_or_reuse(ClaimKey("turn", "retry", "fp", 0), 1, "legacy-chain")
    assert decision.allow_effort and claim.write_record is None
    assert dict(adapter._entries) == records and dict(guard._entries) == entries
    assert dict(index._links) == links
    assert index.resolve(_history() + [{"role": "assistant", "content": "next"}]) == chain
    assert perf_counter() - started < 1.0
    _flags(monkeypatch, True)
    assert adapter.claim_or_reuse(ClaimKey("turn", "retry", "fp", 0), 2, "unused").chain_id == "chain"
    assert dict(adapter._entries) == records


def test_three_repeat_reliability_ab_protocol(monkeypatch, runtime):
    for repeat in range(3):
        baseline = _workload(monkeypatch, runtime, False)
        candidate = _workload(monkeypatch, runtime, True)
        assert all(value > 0 for value in baseline), (repeat, baseline)
        assert candidate == (0, 0, 0), (repeat, candidate)
        _cache_budget(runtime[0].CapabilityGuard)
        _transition_budget()
        _memory_budget(runtime[0].CapabilityGuard)
        _rollback(monkeypatch, runtime)
