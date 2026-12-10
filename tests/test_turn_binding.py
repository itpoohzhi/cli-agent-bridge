"""Turn-binding regression tests; execution requires the complete repository."""
import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from typing import cast
from unittest.mock import Mock, patch

import pytest

from adapters.stdio_drivers.muse_retained_turn import bind_muse_turn_scope
from adapters.stdio_drivers.muse_session_lifecycle import MuseRetainingDriver
from core.stdio_resident import runtime_wire
from core.stdio_resident.mcp_capture_server import (
    McpLoopbackServer,
    TurnMcpSessionSpec,
    TurnWireSessionScope,
)
from core.stdio_resident.mcp_tool_capture import (
    McpToolCaptureSession,
    McpToolCaptureSpec,
    ToolMode,
)
from core.stdio_resident.turn_binding import (
    TurnBindingError,
    TurnBindingReceipt,
    require_valid_binding,
    verify_binding_receipt,
)


def test_muse_wire_rejects_unbound_cancel_before_sending() -> None:
    driver = MuseRetainingDriver()
    handle = Mock(generation=1)
    spec = TurnMcpSessionSpec(
        mcp_url="http://127.0.0.1:49999/mcp", gateway_epoch=1,
    )
    with (
        TurnWireSessionScope.bind(spec) as scope,
        patch.object(driver, "prepare_turn", return_value=True) as prepare,
        patch.object(driver, "encode_turn", return_value=b"prompt") as encode,
    ):
        assert not scope.binding_receipt().has_cancel_builder
        with pytest.raises(TurnBindingError, match="missing_or_stale_turn_binding"):
            runtime_wire._send_turn_input(driver, handle, "prompt", {}, 1.0)  # pyright: ignore[reportPrivateUsage]
        prepare.assert_called_once_with(handle, {}, timeout_s=1.0)
        encode.assert_not_called()
        handle.write.assert_not_called()


@pytest.mark.parametrize("gateway_epoch", [0, -1])
def test_muse_binding_rejects_active_mcp_invalid_epoch(gateway_epoch: int) -> None:
    spec = TurnMcpSessionSpec(
        mcp_url="http://127.0.0.1:49999/mcp", gateway_epoch=gateway_epoch,
        persistent_gateway=True, gateway_kind="persistent",
    )
    with TurnWireSessionScope.bind(spec) as scope:
        with pytest.raises(TurnBindingError):
            _ = bind_muse_turn_scope(scope, "sid-1")


def test_gateway_epoch_is_read_only() -> None:
    session = cast(McpToolCaptureSession, Mock())
    server = McpLoopbackServer(session, gateway_epoch=7)
    assert server.gateway_epoch == 7
    assert server.session is session
    with pytest.raises(AttributeError):
        setattr(server, "gateway_epoch", 8)
    assert server.gateway_epoch == 7
    server.swap_session(None)
    assert server.session is None
    server.swap_session(session)
    assert server.session is session


@pytest.mark.parametrize("field,value", [("gateway_epoch", 8), ("gateway_kind", "persistent")])
def test_session_spec_is_frozen(field: str, value: object) -> None:
    spec = TurnMcpSessionSpec(gateway_epoch=7)
    with pytest.raises((FrozenInstanceError, AttributeError)):
        setattr(spec, field, value)
    assert spec.gateway_epoch == 7
    assert spec.gateway_kind == "ephemeral"


def test_session_spec_redacts_secrets_and_keeps_defaults() -> None:
    defaults = TurnMcpSessionSpec()
    assert defaults.gateway_epoch == 0
    assert defaults.gateway_kind == "ephemeral"
    url = "http://127.0.0.1:12345/private-secret-path"
    token = "private-bearer-secret"
    spec = TurnMcpSessionSpec(mcp_url=url, bearer_token=token)
    rendered = repr(spec)
    assert url not in rendered
    assert token not in rendered
    assert "mcp_url=<redacted>" in rendered
    assert "bearer_token=<redacted>" in rendered


def test_registration_receipt_and_scope_cleanup() -> None:
    spec = TurnMcpSessionSpec(mcp_url="http://localhost/mcp", gateway_epoch=7)
    seen: list[Mapping[str, object]] = []

    def builder(context: Mapping[str, object]) -> bytes:
        seen.append(context)
        return b"cancel"

    previous = TurnWireSessionScope.current()
    with TurnWireSessionScope.bind(spec) as scope:
        assert TurnWireSessionScope.current() is scope
        assert not scope.binding_receipt().has_cancel_builder
        receipt = scope.register_cancel_builder(builder, session_id="session-1")
        assert isinstance(receipt, TurnBindingReceipt)
        assert receipt.session_id == "session-1"
        assert receipt.gateway_kind == "ephemeral"
        assert receipt.gateway_epoch == 7
        assert receipt.lease_token == scope.lease_token
        assert receipt.has_cancel_builder
        assert verify_binding_receipt(receipt, mcp_active=True, expected_lease_token=scope.lease_token, expected_gateway_epoch=7)
        assert require_valid_binding(receipt, mcp_active=True, expected_lease_token=scope.lease_token, expected_gateway_epoch=7) == receipt
        context: dict[str, object] = {"turn_id": "turn-1"}
        assert scope.build_cancel_payload(context) == b"cancel"
        assert seen == [context]
    assert TurnWireSessionScope.current() is previous
    assert scope.build_cancel_payload() is None
    assert not scope.binding_receipt().has_cancel_builder
    with pytest.raises(TurnBindingError, match="scope_unbound"):
        scope.register_cancel_builder(builder)
    assert seen == [context]


def test_old_lease_cannot_dispatch_active_turn_cancel() -> None:
    spec = TurnMcpSessionSpec(mcp_url="http://localhost/mcp")
    first = Mock(return_value=b"first")
    second = Mock(return_value=b"second")
    with TurnWireSessionScope.bind(spec) as scope1:
        scope1.register_cancel_builder(first, session_id="session-1")
        old_token = scope1.lease_token
    with TurnWireSessionScope.bind(spec) as scope2:
        scope2.register_cancel_builder(second, session_id="session-2")
        assert scope2.lease_token != old_token
        assert scope1.build_cancel_payload(lease_token=old_token) is None
        assert scope2.build_cancel_payload(lease_token=old_token) is None
        first.assert_not_called()
        second.assert_not_called()
        assert scope2.build_cancel_payload(lease_token=scope2.lease_token) == b"second"
        second.assert_called_once_with({})


@pytest.mark.parametrize(
    "spec,expected",
    [
        (TurnMcpSessionSpec(), "none"),
        (TurnMcpSessionSpec(mcp_url="http://localhost/mcp"), "ephemeral"),
        (TurnMcpSessionSpec(mcp_url="http://localhost/mcp", gateway_kind="custom"), "custom"),
        (TurnMcpSessionSpec(persistent_gateway=True), "persistent"),
    ],
)
def test_receipt_gateway_kind(spec: TurnMcpSessionSpec, expected: str) -> None:
    with TurnWireSessionScope.bind(spec) as scope:
        receipt = scope.binding_receipt()
        assert receipt.gateway_kind == expected
        assert receipt.session_id == ""
        assert not receipt.has_cancel_builder


def test_nested_scope_restoration_and_exception_cleanup() -> None:
    previous = TurnWireSessionScope.current()
    inner: TurnWireSessionScope | None = None
    with TurnWireSessionScope.bind(TurnMcpSessionSpec()) as outer:
        with pytest.raises(RuntimeError, match="turn failed"):
            with TurnWireSessionScope.bind(TurnMcpSessionSpec()) as inner:
                inner.register_cancel_builder(lambda _: b"inner")
                assert inner.lease_token != outer.lease_token
                raise RuntimeError("turn failed")
        assert TurnWireSessionScope.current() is outer
        assert inner is not None and inner.build_cancel_payload() is None
        outer.register_cancel_builder(lambda _: b"outer")
        assert outer.build_cancel_payload() == b"outer"
    assert TurnWireSessionScope.current() is previous


def test_loopback_auth_and_inactive_capture_rejection() -> None:
    schemas = {"alpha": {"type": "function", "function": {"name": "alpha", "description": "a", "parameters": {"type": "object", "properties": {}, "required": []}}}}
    sess = McpToolCaptureSession(McpToolCaptureSpec.create(schemas, tool_mode=ToolMode.EMULATE))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "alpha", "arguments": {}},
    }).encode("utf-8")
    with McpLoopbackServer(sess, cancel_wait_s=0.2, gateway_epoch=11) as srv:
        assert srv.gateway_epoch == 11
        request = urllib.request.Request(
            srv.url, data=payload,
            headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            with opener.open(request, timeout=2):
                pytest.fail("Expected invalid bearer rejection")
        assert exc.value.code == 401
        headers = {"Authorization": f"Bearer {srv.auth_spec.bearer_token}", "Content-Type": "application/json"}
        request = urllib.request.Request(
            f"http://127.0.0.1:{srv.port}/wrong", data=payload, headers=headers,
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            with opener.open(request, timeout=2):
                pytest.fail("Expected invalid path rejection")
        assert exc.value.code == 403
        srv.swap_session(None)
        request = urllib.request.Request(srv.url, data=payload, headers=headers)
        with opener.open(request, timeout=2) as response:
            assert response.status == 200
            assert json.loads(response.read())["error"]["code"] == -32000
        assert srv.anomalous is True
