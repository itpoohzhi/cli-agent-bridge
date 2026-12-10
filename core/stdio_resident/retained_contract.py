"""Pure compatibility rules for retained resident turns."""

from dataclasses import dataclass
from typing import Literal

GatewayKind = Literal["none", "ephemeral", "persistent"]
RetainedDecisionKind = Literal["fresh", "reuse", "retire", "reject"]


@dataclass(frozen=True, slots=True, repr=False)
class RetainedFingerprint:
    process_identity: str
    process_generation: int
    scoped_identity: str
    model_id: str
    effort: str
    cwd: str
    tools_mode: str
    tools_digest: str
    gateway_endpoint: str
    gateway_kind: GatewayKind
    gateway_epoch: int

    def __repr__(self) -> str:
        return (
            "RetainedFingerprint("
            f"process_identity={self.process_identity!r}, "
            f"process_generation={self.process_generation!r}, "
            "scoped_identity=<redacted>, "
            f"model_id={self.model_id!r}, "
            f"effort={self.effort!r}, "
            f"cwd={self.cwd!r}, "
            f"tools_mode={self.tools_mode!r}, "
            f"tools_digest={self.tools_digest!r}, "
            "gateway_endpoint=<redacted>, "
            f"gateway_kind={self.gateway_kind!r}, "
            f"gateway_epoch={self.gateway_epoch!r})"
        )


@dataclass(frozen=True, slots=True)
class RetainedTurnContract:
    fingerprint: RetainedFingerprint
    is_zero_canon: bool
    allow_retain: bool
    mcp_active: bool
    persistent_policy: bool
    tracker_action: str = "full"
    binding_valid: bool = True


@dataclass(frozen=True, slots=True)
class RetainedDecision:
    kind: RetainedDecisionKind
    reason: str
    retire_sid: str | None = None
    require_full_prompt: bool = False
    leave_after_turn: bool = False


def mismatch_reason(
    existing: RetainedFingerprint, current: RetainedFingerprint
) -> str | None:
    if existing.process_identity != current.process_identity:
        return "process_changed"
    if not current.process_generation >= existing.process_generation >= 0:
        return "generation_regressed"
    comparisons = (
        (existing.scoped_identity != current.scoped_identity, "identity_changed"),
        (
            existing.model_id != current.model_id or existing.effort != current.effort,
            "model_or_effort_changed",
        ),
        (existing.cwd != current.cwd, "cwd_changed"),
        (existing.tools_mode != current.tools_mode, "tools_mode_changed"),
        (existing.tools_digest != current.tools_digest, "digest_changed"),
        (
            existing.gateway_endpoint != current.gateway_endpoint,
            "gateway_endpoint_changed",
        ),
        (existing.gateway_kind != current.gateway_kind, "gateway_kind_changed"),
        (existing.gateway_epoch != current.gateway_epoch, "gateway_epoch_changed"),
    )
    for differs, reason in comparisons:
        if differs:
            return reason
    return None


def _nonretained_reason(contract: RetainedTurnContract) -> str | None:
    if contract.is_zero_canon:
        return "zero_canon"
    if contract.mcp_active and (
        not contract.persistent_policy
        or contract.fingerprint.gateway_kind != "persistent"
    ):
        return "ephemeral_mcp_forbidden"
    if contract.mcp_active and contract.fingerprint.gateway_epoch <= 0:
        return "invalid_gateway_epoch"
    if not contract.allow_retain:
        return "not_retainable"
    return None


def _fresh_decision(
    reason: str,
    existing_sid: str | None,
    contract: RetainedTurnContract,
    *,
    leave_after_turn: bool = False,
) -> RetainedDecision:
    return RetainedDecision(
        kind="fresh",
        reason=reason,
        retire_sid=existing_sid,
        require_full_prompt=contract.tracker_action == "delta",
        leave_after_turn=leave_after_turn,
    )


def evaluate_retained_decision(
    existing_fp: RetainedFingerprint | None,
    existing_sid: str | None,
    contract: RetainedTurnContract,
) -> RetainedDecision:
    if contract.mcp_active and not contract.binding_valid:
        return RetainedDecision(
            kind="reject",
            reason="binding_missing",
            retire_sid=existing_sid,
            require_full_prompt=True,
            leave_after_turn=True,
        )
    reason = _nonretained_reason(contract)
    if reason is not None:
        return _fresh_decision(
            reason, existing_sid, contract, leave_after_turn=True
        )
    if existing_fp is None or not existing_sid:
        return _fresh_decision("no_existing_session", None, contract)
    reason = mismatch_reason(existing_fp, contract.fingerprint)
    if reason is not None:
        return _fresh_decision(reason, existing_sid, contract)
    return RetainedDecision(kind="reuse", reason="compatible_reuse")
