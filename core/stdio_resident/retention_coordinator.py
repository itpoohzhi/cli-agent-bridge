"""Per-turn retention coordinator: veto, facts, proof, decision, release, telemetry.

Proofs come only from the proof router; "off" and "shadow" never reset or release.
If an exception escapes in live mode, the caller must retire the handle.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Protocol, runtime_checkable

from . import retention_config as rcfg
from . import retention_contract as rc
from . import retention_proof_router as rp

ResetExecutor = Callable[[], rp.ResetObservation]
_Probe = Callable[[], bool]
_Stops = Callable[[], "rc.LifecycleStop | None"]
_FORBIDDEN_KEYS = frozenset(
    ("cursor_digest", "session_id", "thread_id", "prompt")
    + ("visible_text", "raw_cursor", "identity_key")
)


@runtime_checkable
class ReleasePort(Protocol):
    """Authoritative lease release; each call returns True once applied."""

    supports_affinity_eviction: bool

    def release_keep_resumable(self, handle_id: str) -> bool: ...
    def release_keep_fresh_only(self, handle_id: str) -> bool: ...
    def release_retire(self, handle_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class TurnOutcomeRecord:
    contract_decision: rc.RetentionDecision | None
    effective_disposition: rc.Disposition | None
    telemetry: dict[str, object] | None
    reset_rpcs_called: int
    release_calls: tuple[str, ...]
    quarantined: bool
    record_failure_called: bool
    synthetic_http_502: bool


@dataclass(frozen=True, slots=True)
class ShadowSampleStats:
    ordinary_turns: int
    thinking_only_turns: int
    shadow_rpcs: int
    shadow_mutations: int
    redaction_leaks: int
    diverged_turns: int


def shadow_promotion_ready(
    stats: ShadowSampleStats,
    *,
    min_ordinary: int,
    min_thinking_only: int,
    max_diverge_rate: float,
) -> tuple[bool, str]:
    """Return (ready, reason), failing closed on the first violated gate."""
    rate = stats.diverged_turns / max(1, stats.ordinary_turns)
    gates = (
        (min_ordinary < 0 or min_thinking_only < 0, "invalid_threshold"),
        (not 0.0 <= max_diverge_rate <= 1.0, "invalid_threshold"),
        (stats.shadow_rpcs != 0, "shadow_rpcs"),
        (stats.shadow_mutations != 0, "shadow_mutations"),
        (stats.redaction_leaks != 0, "redaction_leaks"),
        (stats.ordinary_turns < min_ordinary, "insufficient_ordinary"),
        (stats.thinking_only_turns < min_thinking_only, "insufficient_thinking_only"),
        (not 0.0 <= rate <= max_diverge_rate, "diverge_rate"),
    )
    reason = next((name for failed, name in gates if failed), "")
    return not reason, reason or "ready"


def build_sanitized_telemetry(
    decision: rc.RetentionDecision,
    facts: rc.TurnRetentionFacts,
    *,
    driver_id: str,
    mode: str,
    proof_kind: rc.ProofKind,
    capabilities: frozenset[rc.Capability],
    cursor_state: rp.CursorState,
    effective_disposition: rc.Disposition | None,
    veto_reason: str,
    legacy_disposition: rc.Disposition | None,
    correlation_id: str = "",
) -> dict[str, object]:
    """Extend the frozen contract event with allowlisted scalar diagnostics."""
    raw = rc.build_turn_telemetry_event(decision, facts, correlation_id=correlation_id)
    event: dict[str, object] = {k: raw[k] for k in raw if k not in _FORBIDDEN_KEYS}
    comparison = "NOT_COMPARABLE"
    if legacy_disposition is not None:
        matched = legacy_disposition is decision.disposition
        comparison = "MATCH" if matched else "DIVERGED"
    effective = effective_disposition.value if effective_disposition else None
    return event | {
        "driver": driver_id,
        "mode": mode,
        "proof_kind": proof_kind.value,
        "capabilities": sorted(str(item.value) for item in capabilities),
        "cursor_state": cursor_state.value,
        "contract_disposition": decision.disposition.value,
        "effective_disposition": effective,
        "veto_reason": veto_reason,
        "legacy_comparison": comparison,
    }


@dataclass(slots=True)
class _Turn:
    config: rcfg.RetentionConfig
    port: rp.DriverSyncPort
    ticket: rp.TurnTicket
    policy: rc.RetentionPolicy
    veto: rp.PreTurnVeto
    facts: rc.TurnRetentionFacts
    routed: rp.RoutedProof
    reset_rpcs: int = 0
    quarantined: bool = False
    calls: list[str] = field(default_factory=list)

    def settle_proof(
        self, run: ResetExecutor | None, probe: _Probe | None, stops: _Stops | None
    ) -> None:
        """Run at most one reset, and only when it is eligible and still wanted."""
        if self._cut(probe) or run is None or not self._may_reset():
            return
        if self._cut(probe):  # the client may have left while eligibility was checked
            return
        self.reset_rpcs = 1
        try:
            observation = run()
            stop = stops() if stops is not None else None
            if stop is not None:
                self.facts = replace(self.facts, lifecycle_stop=stop)
            if self._cut(probe):
                return
            self.routed = rp.route_reset_proof(self.ticket, self.port, observation)
        except Exception:  # lease state is unknown: quarantine, never retry
            self.quarantined = True
            self.routed = rp.RoutedProof(
                rp.no_proof(), rp.CursorState.INVALID, "reset_exception"
            )

    def _cut(self, probe: _Probe | None) -> bool:
        gone = rc.LifecycleStop.DISCONNECTED
        try:
            cut = probe is not None and probe() is not False
        except Exception:
            self.quarantined = True
            cut = True
        if cut:
            self.facts = replace(self.facts, lifecycle_stop=gone)
        return self.facts.lifecycle_stop is gone

    def _may_reset(self) -> bool:
        return (
            self.routed.proof.kind is rc.ProofKind.NONE
            and rc.Capability.FRESH_RESET in self.policy.capabilities
            and self.veto.allowed
            and rp.is_thinking_only_eligible(self.facts, self.policy, self.veto)[0]
        )

    def release(
        self, wanted: rc.Disposition, target: ReleasePort | None, handle_id: str
    ) -> rc.Disposition:
        """Apply the wanted release, retiring on any refusal or doubt."""
        if target is None:
            return rc.Disposition.RETIRE
        safe = self.veto.allowed and not self.quarantined and not self._cut(None)
        kept = False
        if safe and wanted is rc.Disposition.KEEP_RESUMABLE:
            action = target.release_keep_resumable
            kept = self._call(action, handle_id, "release_keep_resumable")
        elif safe and wanted is rc.Disposition.KEEP_FRESH_ONLY:
            action = target.release_keep_fresh_only
            kept = (
                target.supports_affinity_eviction
                and self._call(self.port.on_keep_fresh_only, handle_id)
                and self._call(action, handle_id, "release_keep_fresh_only")
            )
        if kept:
            return wanted
        if not self._call(target.release_retire, handle_id, "release_retire"):
            self.quarantined = True
        return rc.Disposition.RETIRE

    def _call(self, action: Callable[[str], bool], handle: str, name: str = "") -> bool:
        if name:
            self.calls.append(name)
        try:
            return action(handle) is True
        except Exception:  # a release that raised leaves the lease uncertain
            self.quarantined = True
            return False

    def finish(
        self,
        decision: rc.RetentionDecision,
        effective: rc.Disposition | None,
        legacy: rc.Disposition | None,
        correlation_id: str,
    ) -> TurnOutcomeRecord:
        event = build_sanitized_telemetry(
            decision,
            self.facts,
            driver_id=self.config.driver_id,
            mode=self.config.mode,
            proof_kind=self.routed.proof.kind,
            capabilities=self.policy.capabilities,
            cursor_state=self.routed.cursor_state,
            effective_disposition=effective,
            veto_reason=self.veto.reason,
            legacy_disposition=legacy,
            correlation_id=correlation_id,
        )
        rpcs, calls, held = self.reset_rpcs, tuple(self.calls), self.quarantined
        return TurnOutcomeRecord(
            decision, effective, event, rpcs, calls, held, False, False
        )


def _limits_unset(
    config: rcfg.RetentionConfig, target: ReleasePort | None, handle_id: str
) -> TurnOutcomeRecord:
    reason = config.config_error or "limits_unset"
    event: dict[str, object] = {"driver": config.driver_id, "mode": config.mode}
    event |= {"legacy_comparison": "NOT_COMPARABLE", "reason": reason}
    if config.mode != "live":
        return TurnOutcomeRecord(None, None, event, 0, (), False, False, False)
    quarantined = False
    if target is not None:
        try:
            quarantined = target.release_retire(handle_id) is not True
        except Exception:
            quarantined = True
    calls = ("release_retire",) if target is not None else ()
    retire = rc.Disposition.RETIRE
    event["effective_disposition"] = retire.value
    return TurnOutcomeRecord(None, retire, event, 0, calls, quarantined, False, False)


def evaluate_turn_retention(
    *,
    config: rcfg.RetentionConfig,
    receipts: rcfg.ProbeReceipts,
    port: rp.DriverSyncPort,
    ctx: rp.DriverTurnContext,
    ticket: rp.TurnTicket,
    signals: rp.RawTurnSignals,
    ledger: rp.TurnLedger,
    handle_id: str,
    obs: rp.RawCursorObservation | None = None,
    reset_executor: ResetExecutor | None = None,
    disconnect_probe: Callable[[], bool] | None = None,
    lifecycle_stop_resampler: Callable[[], rc.LifecycleStop | None] | None = None,
    release_port: ReleasePort | None = None,
    legacy_disposition: rc.Disposition | None = None,
    correlation_id: str = "",
) -> TurnOutcomeRecord:
    """Evaluate one turn; composite reset executors must re-probe between sub-steps."""
    if config.mode == "off" and config.config_error is None:
        return TurnOutcomeRecord(None, None, None, 0, (), False, False, False)
    if config.config_error is not None:
        return _limits_unset(config, release_port, handle_id)
    veto = port.pre_turn_veto(ctx)
    if not isinstance(veto, rp.PreTurnVeto):
        raise TypeError("pre_turn_veto must return PreTurnVeto")
    facts = rp.build_turn_facts(ticket, signals)
    if (base := config.to_policy(receipts)) is None:
        return _limits_unset(config, release_port, handle_id)
    allowed = port.allowed_capabilities(ctx, base.capabilities)
    policy = replace(base, capabilities=base.capabilities & allowed)
    routed = rp.route_passive_proof(ticket, facts, policy, port, obs, ledger) if veto.allowed else rp.RoutedProof(rp.no_proof(), rp.CursorState.NONE, veto.reason)
    turn = _Turn(config, port, ticket, policy, veto, facts, routed)
    if config.mode == "live":
        turn.settle_proof(reset_executor, disconnect_probe, lifecycle_stop_resampler)
    decision = rc.decide_retention(turn.facts, policy, turn.routed.proof)
    effective: rc.Disposition | None = None
    if config.mode == "live":
        effective = turn.release(decision.disposition, release_port, handle_id)
    return turn.finish(decision, effective, legacy_disposition, correlation_id)
