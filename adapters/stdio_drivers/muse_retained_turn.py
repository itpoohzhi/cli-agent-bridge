"""Build retained Muse turn contracts and validate turn-scoped bindings."""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass

from adapters.stdio_drivers.muse_mcp_wire import register_muse_turn_cancel
from core.stdio_resident.mcp_capture_server import TurnWireSessionScope
from core.stdio_resident.retained_contract import (
    GatewayKind,
    RetainedDecision,
    RetainedFingerprint,
    RetainedTurnContract,
    evaluate_retained_decision,
)
from core.stdio_resident.turn_binding import (
    TurnBindingError,
    TurnBindingReceipt,
    require_valid_binding,
)


@dataclass(frozen=True, slots=True)
class MuseTurnInputs:
    handle_id: str
    generation: int
    model_id: str
    zero_canon: bool
    new_thread: bool
    tracker_action: str
    ctx: Mapping[str, object]
    scope: TurnWireSessionScope | None


def _conversation_key(ctx: Mapping[str, object]) -> str:
    return "" if ctx.get("ephemeral") else str(ctx.get("conversation_key") or "").strip()


def _scoped_identity(ctx: Mapping[str, object]) -> str:
    conv = _conversation_key(ctx)
    return f"{ctx.get('principal_hash') or ''}|{ctx.get('review_profile') or ''}|{conv}"


def _gateway_kind(mcp_url: str, persistent: bool) -> GatewayKind:
    if not mcp_url:
        return "none"
    return "persistent" if persistent else "ephemeral"


def _scope_fields(
    scope: TurnWireSessionScope | None,
) -> tuple[str, str, str, GatewayKind, int]:
    if scope is None:
        return "", "none", "", "none", 0
    spec = scope.spec
    mcp_url = str(spec.mcp_url or "")
    tools_mode = "emulate" if (spec.emulate_tools or mcp_url) else "none"
    tools_digest = str(spec.tool_schemas_digest or "")
    gw_kind = _gateway_kind(mcp_url, bool(spec.persistent_gateway))
    return mcp_url, tools_mode, tools_digest, gw_kind, int(spec.gateway_epoch)


def build_muse_fingerprint(inputs: MuseTurnInputs) -> RetainedFingerprint:
    ctx = inputs.ctx
    scoped = _scoped_identity(ctx)
    effort = str(ctx.get("effort") or ctx.get("reasoning_effort") or "")
    cwd = str(ctx.get("cwd") or "")
    mcp_url, tools_mode, tools_digest, gw_kind, gw_epoch = _scope_fields(inputs.scope)
    return RetainedFingerprint(
        process_identity=inputs.handle_id,
        process_generation=inputs.generation,
        scoped_identity=scoped,
        model_id=inputs.model_id,
        effort=effort,
        cwd=cwd,
        tools_mode=tools_mode,
        tools_digest=tools_digest,
        gateway_endpoint=mcp_url,
        gateway_kind=gw_kind,
        gateway_epoch=gw_epoch,
    )


def build_muse_turn_contract(inputs: MuseTurnInputs) -> RetainedTurnContract:
    fp = build_muse_fingerprint(inputs)
    conv = _conversation_key(inputs.ctx)
    mcp_active = bool(fp.gateway_endpoint)
    persistent_policy = bool(
        inputs.scope is not None and inputs.scope.spec.persistent_gateway
    )
    allow_retain = not inputs.zero_canon and not inputs.new_thread and bool(conv)
    return RetainedTurnContract(
        fingerprint=fp,
        is_zero_canon=inputs.zero_canon,
        allow_retain=allow_retain,
        mcp_active=mcp_active,
        persistent_policy=persistent_policy,
        tracker_action=inputs.tracker_action,
    )


def decide_muse_turn(
    existing_fp: RetainedFingerprint | None,
    existing_sid: str | None,
    inputs: MuseTurnInputs,
) -> tuple[RetainedFingerprint, RetainedDecision]:
    contract = build_muse_turn_contract(inputs)
    decision = evaluate_retained_decision(existing_fp, existing_sid, contract)
    return contract.fingerprint, decision


def bind_muse_turn_scope(
    scope: TurnWireSessionScope | None,
    session_id: str,
) -> TurnBindingReceipt | None:
    if scope is None:
        return None
    receipt = register_muse_turn_cancel(scope, session_id)
    if scope.spec.mcp_url:
        if scope.spec.gateway_epoch > 0:
            require_valid_binding(
                receipt,
                mcp_active=True,
                expected_lease_token=scope.lease_token,
                expected_gateway_epoch=scope.spec.gateway_epoch,
            )
        elif not (
            receipt is not None
            and receipt.has_cancel_builder
            and bool(receipt.session_id.strip())
            and hmac.compare_digest(receipt.lease_token, scope.lease_token)
        ):
            raise TurnBindingError("missing_or_stale_turn_binding")
    return receipt
