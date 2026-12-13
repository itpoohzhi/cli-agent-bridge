"""W28: joint contracts at pure policy and existing adapter boundaries."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import turn_finalization as finalization
from core.capability_cache_policy import (
    CapabilityCacheConfig,
    CapabilityEvent,
    CapabilityState,
    CatalogScope,
    evaluate_capability_transition,
)
from core.cli_upstream_diag import (
    DiagConfig,
    UpstreamOutcome,
    classify_cli_upstream,
    is_watchdog_stop_reason,
)
from core.compaction_margin import (
    CompactionPolicyInput,
    evaluate_compaction_margin,
    validate_compaction_both_bases,
)
from core.continuity_claim_policy import (
    ClaimAction,
    ClaimKey,
    ContinuityPolicyConfig,
    evaluate_continuity_claim,
)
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
    is_stream_alive,
    step_stream_termination,
)


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "bridges/agy-bridge")
    )
    monkeypatch.setenv("AGY_CAPABILITY_REJECT_THRESHOLD", "2")
    monkeypatch.setenv("AGY_CAPABILITY_SOFT_TTL_S", "30")
    monkeypatch.setenv("AGY_CAPABILITY_CONFIRMED_TTL_S", "300")
    guard = import_module("agy_runtime.capability_guard")
    effort = import_module("agy_runtime.effort_reject_fallback")
    effort.clear_effort_rejections()
    try:
        yield guard, effort
    finally:
        effort.clear_effort_rejections()


def _partial_exit():
    # Exercise the real finalization fallback after a non-final resolution.
    snapshot = SimpleNamespace(
        result=SimpleNamespace(rc=1, result_status=""),
        delivery=SimpleNamespace(pieces_empty=False),
    )
    ports = finalization.DonePorts(
        lambda *args: args, lambda text: None,
        lambda events: None, lambda: False,
    )
    request = finalization.DoneRequest((1, "partial text", None), {}, ("", ""))
    runtime = finalization.DoneRuntimePorts(lambda: snapshot)
    return finalization._legacy_done(
        request, ports, snapshot, SimpleNamespace(final=False), runtime,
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


def test_compaction_both_bases_joint_budget():
    policy = CompactionPolicyInput(
        1048576, 65536, 0.50, 0.15, 56000, 800000, 262144, 16384,
    )
    effective, full = validate_compaction_both_bases(policy)
    assert effective == evaluate_compaction_margin(policy)
    assert (effective.trigger_tokens, effective.retain_tokens) == (491520, 147456)
    assert (effective.shadowed_tokens, effective.safe_margin_overhead) == (
        288064, 252480,
    )
    assert effective.is_safe and full.is_safe
    unsafe = CompactionPolicyInput(
        1048576, 65536, 0.16, 0.10, 56000, 800000, 262144, 16384,
    )
    with pytest.raises(ValueError, match="shadowed_tokens"):
        validate_compaction_both_bases(unsafe)


def test_partial_exit_finalization_and_terminal_fencing(monkeypatch):
    state = StreamFsmState(StreamPhase.OPEN, 7, True, True, False)
    event = StreamEvent("process_exit", 7, rc=1)
    for enabled in ("1", "0"):
        monkeypatch.setenv("AGY_HONEST_TERMINATION_V2", enabled)
        assert honest_termination_v2_enabled() is (enabled == "1")
        terminal = _partial_exit()
        assert terminal[:2] == (("error", 1) if enabled == "1" else ("done", 1))
        step = step_stream_termination(
            state, event, TerminationPolicyConfig(enabled=enabled == "1"),
        )
        assert step.next_state.outcome is StreamOutcomeKind.ERROR
        assert step.emit_error_frame and step.emit_done_frame
        duplicate = step_stream_termination(
            step.next_state, event, TerminationPolicyConfig(enabled=True),
        )
        assert not duplicate.emit_error_frame and not duplicate.emit_done_frame
    assert is_stream_alive(130, 0, 129, TerminationPolicyConfig()) == (
        True, "sqlite_progress_active",
    )


def test_continuity_retry_fork_and_legacy_reader(monkeypatch):
    monkeypatch.setenv("AGY_CONTINUITY_TWO_PHASE", "1")
    assert continuity_two_phase_enabled()
    adapter = ContinuityIndexAdapter()
    first = adapter.claim_or_reuse(ClaimKey("turn", "retry", "a", 0), 10, "chain-a")
    retry = adapter.claim_or_reuse(ClaimKey("turn", "retry", "a", 0), 11, "unused")
    fork = adapter.claim_or_reuse(ClaimKey("turn", "retry", "b", 0), 12, "chain-b")
    assert retry.action is ClaimAction.IDEMPOTENT_REUSE
    assert retry.chain_id == first.chain_id != fork.chain_id
    assert fork.action is ClaimAction.FORK_ISOLATE
    assert not retry.is_self_tombstone and not fork.is_self_tombstone
    pure = evaluate_continuity_claim(
        first.write_record, ClaimKey("turn", "retry", "a", 0), 11,
        ContinuityPolicyConfig(enabled=True), "unused",
    )
    assert pure == retry
    logs = []
    chains = iter((f"chain-{number}" for number in range(20)))
    index = ContinuityIndex(
        ContinuityConfig(log_fn=logs.append), clock=lambda: 10,
        new_chain=lambda: next(chains),
    )
    history = _history()
    chain = index.resolve(history)
    assert index.resolve(history) == chain
    assert not any("tombstone" in line for line in logs)
    entries = dict(index._links)
    records = dict(adapter._entries)
    monkeypatch.setenv("AGY_CONTINUITY_TWO_PHASE", "0")
    assert not continuity_two_phase_enabled()
    assert dict(index._links) == entries
    disabled = adapter.claim_or_reuse(ClaimKey("turn", "retry", "a", 0), 13, "legacy")
    assert disabled.write_record is None and dict(adapter._entries) == records
    assert index.resolve(history + [{"role": "assistant", "content": "next"}]) == chain


def test_watchdog_diagnostics_redacted_and_byte_bounded():
    assert is_watchdog_stop_reason(True, "first_token_timeout") is True
    secret = "token-private-123"
    result = classify_cli_upstream(
        UpstreamOutcome(1, "first_token_timeout", "partial", "ж" * 5000 + secret),
        lambda text: text.replace(secret, "[REDACTED]"), DiagConfig(4096, True),
    )
    assert result.http_status == 504
    assert result.category == "PROXY_NO_RESPONSE"
    assert result.truncated and len(result.diag_tail.encode("utf-8")) <= 4096
    assert secret not in result.diag_tail and "[REDACTED]" in result.diag_tail


def test_effort_origin_hysteresis_and_scope_isolation(monkeypatch, runtime):
    guard_module, effort = runtime
    monkeypatch.setenv("AGY_CAPABILITY_POLICY_V2", "1")
    assert guard_module.capability_policy_v2_enabled()
    effort.record_effort_rejection("model", "high", is_origin_error=True)
    assert not effort.is_effort_rejected("model", "high")
    effort.record_effort_rejection("model", "high")
    assert not effort.is_effort_rejected("model", "high")
    effort.record_effort_rejection("model", "high")
    assert effort.is_effort_rejected("model", "high")
    for scope in ({"scope_binary_sha": "other"}, {"scope_account": "other"}):
        assert not effort.is_effort_rejected("model", "high", **scope)
    assert not effort.is_effort_rejected("other-model", "high")
    assert not effort.is_effort_rejected("model", "low")
    config = CapabilityCacheConfig(enabled=True)
    origin = evaluate_capability_transition(None, CapabilityEvent.ORIGIN_ERROR, 0, config)
    assert origin.allow_effort and origin.next_entry.state is CapabilityState.UNKNOWN
    guard = guard_module.CapabilityGuard(config)
    scope = CatalogScope("binary", "account", "model", "high")
    first = guard.record_event(scope, CapabilityEvent.CLIENT_400_UNSUPPORTED, 1)
    second = guard.record_event(scope, CapabilityEvent.CLIENT_400_UNSUPPORTED, 2)
    assert first.allow_effort and not second.allow_effort
    assert guard.is_effort_confirmed_missing(scope, 3)
