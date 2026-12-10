"""Security, isolation, Zero-Canon, late-cancel, and redaction tests (VER-018)."""

from __future__ import annotations

import http.client
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

import pytest

from core.resident_identity import (
    IdentityInputs,
    ResidentAuthError,
    resolve_resident_identity,
)
from core.stdio_resident.mcp_capture_server import (
    McpLoopbackServer,
    TurnMcpSessionSpec,
    TurnWireSessionScope,
)
from core.stdio_resident.mcp_tool_capture import McpToolCaptureSpec
from core.stdio_resident.retained_contract import (
    RetainedFingerprint,
    RetainedTurnContract,
    evaluate_retained_decision,
)
from core.stdio_resident.slot_mcp_gateway import build_or_reuse_turn_mcp_context
from core.stdio_resident.turn_binding import (
    ScopedCancelBinding,
    TurnBindingError,
    TurnBindingReceipt,
    require_valid_binding,
    verify_binding_receipt,
)

_HMAC_SECRET = b"0123456789abcdef0123456789abcdef"


@dataclass(frozen=True)
class _FakeEnvelope:
    emulate_tools: bool
    tool_schemas: Mapping[str, object]
    review_profile: str = "standard"
    tool_choice: object = None
    exec_plan: object = None


def _post_loopback(
    port: int,
    path: str,
    payload: Mapping[str, object],
    *,
    auth_header: str | None = None,
) -> tuple[int, dict[str, object] | None]:
    raw = json.dumps(payload).encode("utf-8")
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Content-Length": str(len(raw)),
    }
    if auth_header is not None:
        headers["Authorization"] = auth_header
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
    try:
        conn.request("POST", path, body=raw, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        data = resp.read()
    finally:
        conn.close()
    if not data:
        return status, None
    decoded: object = json.loads(data.decode("utf-8"))
    assert isinstance(decoded, dict)
    return status, cast(dict[str, object], decoded)


def _make_fingerprint(
    *,
    scoped_identity: str = "scoped-id-1",
    gateway_endpoint: str = "http://127.0.0.1:4100/mcp/n1",
    gateway_epoch: int = 1,
) -> RetainedFingerprint:
    return RetainedFingerprint(
        process_identity="proc-1",
        process_generation=1,
        scoped_identity=scoped_identity,
        model_id="test-model",
        effort="medium",
        cwd="/tmp/work",
        tools_mode="emulate",
        tools_digest="digest-1",
        gateway_endpoint=gateway_endpoint,
        gateway_kind="persistent",
        gateway_epoch=gateway_epoch,
    )


def _cancel_payload(_turn_ctx: Mapping[str, object]) -> bytes | None:
    return b"cancel-turn"


def _resolve_for(
    principal_hash: str,
    *,
    subagent_id: str = "",
    require_auth: bool = True,
) -> str:
    headers: dict[str, str] = {"x-dsh-chat-id": "shared-chat-001"}
    req: dict[str, object] = {}
    ident = resolve_resident_identity(
        IdentityInputs(
            request=req,
            headers=headers,
            extra=None,
            secret=_HMAC_SECRET,
            trusted_principal_hash=principal_hash,
            scope="default",
            subagent_id=subagent_id,
            require_auth=require_auth,
        )
    )
    return ident.scoped_session_id


def _wire_spec(tag: str, *, epoch: int = 1) -> TurnMcpSessionSpec:
    return TurnMcpSessionSpec(
        mcp_url=f"http://127.0.0.1:9999/mcp/{tag}",
        bearer_token=f"bearer-{tag}",
        emulate_tools=True,
        persistent_gateway=True,
        gateway_kind="persistent",
        gateway_epoch=epoch,
    )


def test_principal_and_subagent_isolation() -> None:
    """Identical x-dsh-chat-id still isolates principals, subagents, and auth."""
    s_alpha = _resolve_for("a" * 32)
    s_beta = _resolve_for("b" * 32)
    s_sub1 = _resolve_for("a" * 32, subagent_id="subagent-1")
    s_sub2 = _resolve_for("a" * 32, subagent_id="subagent-2")
    assert s_alpha
    assert len({s_alpha, s_beta, s_sub1, s_sub2}) == 4
    with pytest.raises(ResidentAuthError):
        _ = _resolve_for("", require_auth=True)


def test_zero_canon_forces_ephemeral_gateway() -> None:
    """Zero-Canon disables persistent MCP gateway even when enabled in ctx."""
    schemas: dict[str, object] = {
        "lookup": {"type": "object", "properties": {"q": {"type": "string"}}}
    }
    envelope = _FakeEnvelope(
        emulate_tools=True,
        tool_schemas=schemas,
        review_profile="zero_canon",
    )
    ctx: dict[str, object] = {
        "mcp_on": True,
        "suppress_host_tools": True,
        "clean_cli_home": True,
        "persistent_mcp_gateway_enabled": True,
    }
    srv, sess, spec, turn_seq = build_or_reuse_turn_mcp_context(
        envelope, ctx, handle=object()
    )
    try:
        assert srv is not None
        assert sess is not None
        assert spec is not None
        assert spec.persistent_gateway is False
        assert spec.gateway_kind == "ephemeral"
        assert turn_seq is None
    finally:
        if srv is not None:
            srv.close()


def test_zero_canon_forces_fresh_retained_decision() -> None:
    """Zero-Canon forces kind='fresh' and leave_after_turn=True even on match."""
    fp = _make_fingerprint()
    decision = evaluate_retained_decision(
        fp,
        "sid-existing-1",
        RetainedTurnContract(
            fingerprint=fp,
            is_zero_canon=True,
            allow_retain=True,
            mcp_active=True,
            persistent_policy=True,
            binding_valid=True,
        ),
    )
    assert decision.kind == "fresh"
    assert decision.leave_after_turn is True


def test_stale_turn_lease_rejected() -> None:
    """Turn 1 receipt and lease token are rejected on Turn 2 and after unbind."""
    with TurnWireSessionScope.bind(_wire_spec("t1", epoch=1)) as scope_1:
        lease_1 = scope_1.lease_token
        receipt_1 = scope_1.register_cancel_builder(_cancel_payload, session_id="s1")
        assert verify_binding_receipt(
            receipt_1,
            mcp_active=True,
            expected_lease_token=lease_1,
            expected_gateway_epoch=1,
        )
    assert scope_1.build_cancel_payload(lease_token=lease_1) is None

    with TurnWireSessionScope.bind(_wire_spec("t2", epoch=1)) as scope_2:
        lease_2 = scope_2.lease_token
        _ = scope_2.register_cancel_builder(_cancel_payload, session_id="s2")
        assert lease_1 != lease_2
        assert not verify_binding_receipt(
            receipt_1,
            mcp_active=True,
            expected_lease_token=lease_2,
            expected_gateway_epoch=1,
        )
        with pytest.raises(TurnBindingError):
            _ = require_valid_binding(
                receipt_1,
                mcp_active=True,
                expected_lease_token=lease_2,
                expected_gateway_epoch=1,
            )
        assert scope_2.build_cancel_payload(lease_token=lease_1) is None


def test_mismatched_gateway_epoch_rejected() -> None:
    """Binding verification fails when gateway_epoch does not match."""
    with TurnWireSessionScope.bind(_wire_spec("t2", epoch=2)) as scope_2:
        lease_2 = scope_2.lease_token
        receipt_2 = scope_2.register_cancel_builder(_cancel_payload, session_id="s2")
        valid = require_valid_binding(
            receipt_2,
            mcp_active=True,
            expected_lease_token=lease_2,
            expected_gateway_epoch=2,
        )
        assert valid == receipt_2
        assert not verify_binding_receipt(
            receipt_2,
            mcp_active=True,
            expected_lease_token=lease_2,
            expected_gateway_epoch=3,
        )
        with pytest.raises(TurnBindingError):
            _ = require_valid_binding(
                receipt_2,
                mcp_active=True,
                expected_lease_token=lease_2,
                expected_gateway_epoch=3,
            )


def test_loopback_bearer_auth_and_inactive_capture() -> None:
    """Wrong/missing bearer returns 401/403; unbound tools/call sets anomalous."""
    schemas: dict[str, object] = {
        "lookup": {"type": "object", "properties": {"q": {"type": "string"}}}
    }
    envelope = _FakeEnvelope(emulate_tools=True, tool_schemas=schemas)
    ctx: dict[str, object] = {
        "mcp_on": True,
        "suppress_host_tools": True,
        "clean_cli_home": True,
        "persistent_mcp_gateway_enabled": False,
    }
    srv, _, spec, _ = build_or_reuse_turn_mcp_context(envelope, ctx)
    assert isinstance(srv, McpLoopbackServer)
    assert srv.port > 0
    assert spec is not None and spec.bearer_token
    rpc: dict[str, object] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "lookup", "arguments": {"q": "test"}},
    }
    path = srv.auth_spec.capability_path
    try:
        for bad_auth in (None, "Bearer wrong-token"):
            status, _ = _post_loopback(srv.port, path, rpc, auth_header=bad_auth)
            assert status in (401, 403)
            assert not srv.captured_event.is_set()
        _ = srv.swap_session(None)
        assert srv.session is None
        _, body = _post_loopback(
            srv.port, path, rpc, auth_header=f"Bearer {spec.bearer_token}"
        )
        assert body is not None
        err = body.get("error")
        assert isinstance(err, dict)
        assert cast(dict[str, object], err).get("code") == -32000
        assert srv.anomalous is True
        assert not srv.captured_event.is_set()
    finally:
        srv.close()


def test_retained_and_receipt_redaction_in_repr() -> None:
    """RetainedFingerprint and TurnBindingReceipt repr() redact sensitive values."""
    secret_scope = "SECRET_SCOPED_IDENTITY_XYZ"
    secret_endpoint = "http://127.0.0.1:41234/mcp/SECRET_ENDPOINT_NONCE"
    secret_lease = "SECRET_LEASE_TOKEN_XYZ"
    secret_sid = "SECRET_SESSION_ID_XYZ"

    fp_repr = repr(
        _make_fingerprint(
            scoped_identity=secret_scope,
            gateway_endpoint=secret_endpoint,
        )
    )
    receipt_repr = repr(
        TurnBindingReceipt(
            lease_token=secret_lease,
            session_id=secret_sid,
            gateway_kind="persistent",
            gateway_epoch=1,
            has_cancel_builder=True,
        )
    )
    for secret in (secret_scope, secret_endpoint, secret_lease, secret_sid):
        assert secret not in fp_repr
        assert secret not in receipt_repr
    assert "<redacted>" in fp_repr
    assert "<redacted>" in receipt_repr


def test_mcp_cancel_and_identity_redaction_in_repr() -> None:
    """TurnMcpSessionSpec, capture spec, cancel binding, and inputs redact secrets."""
    secret_url = "http://127.0.0.1:41234/mcp/SECRET_URL_NONCE"
    secret_bearer = "SECRET_BEARER_TOKEN_XYZ"
    secret_nonce = "SECRET_CAP_NONCE_XYZ"
    secret_lease = "SECRET_LEASE_TOKEN_XYZ"
    secret_sid = "SECRET_SESSION_ID_XYZ"
    secret_prompt = "SECRET_PROMPT_XYZ"

    spec_repr = repr(
        TurnMcpSessionSpec(
            mcp_url=secret_url,
            bearer_token=secret_bearer,
            emulate_tools=True,
        )
    )
    cap_repr = repr(
        McpToolCaptureSpec(
            nonce=secret_nonce,
            bearer_token=secret_bearer,
            tool_schemas={},
        )
    )
    cancel_repr = repr(
        ScopedCancelBinding(
            lease_token=secret_lease,
            session_id=secret_sid,
            builder=_cancel_payload,
        )
    )
    inputs_repr = repr(
        IdentityInputs(
            request={"prompt": secret_prompt},
            headers={"authorization": f"Bearer {secret_bearer}"},
            extra=None,
            secret=_HMAC_SECRET,
        )
    )
    secrets = (
        secret_url,
        secret_bearer,
        secret_nonce,
        secret_lease,
        secret_sid,
        secret_prompt,
    )
    for secret in secrets:
        for text in (spec_repr, cap_repr, cancel_repr, inputs_repr):
            assert secret not in text
    for text in (spec_repr, cap_repr, cancel_repr):
        assert "<redacted>" in text
