"""Live policy switches and deterministic same-endpoint gateway epochs."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import FrozenInstanceError, dataclass, field, replace
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import Mock, patch

import pytest

from adapters.stdio_drivers import muse_session_lifecycle as lifecycle
from adapters.stdio_drivers.muse_driver import MuseMspDriver
from core.stdio_resident.config import (
    FLAG_PERSISTENT_MCP_GATEWAY_ENABLED,
    StdioPoolConfig,
)
from core.stdio_resident.mcp_capture_server import (
    McpLoopbackServer,
    TurnMcpSessionSpec,
    TurnWireSessionScope,
)
from core.stdio_resident.mcp_tool_capture import (
    McpToolCaptureSession,
    McpToolCaptureSpec,
)
from core.stdio_resident.retained_contract import (
    RetainedFingerprint,
    RetainedTurnContract,
    evaluate_retained_decision,
    mismatch_reason,
)
from core.stdio_resident.slot_mcp_gateway import (
    SlotMcpGatewayRegistry,
    build_or_reuse_turn_mcp_context,
    create_ephemeral_mcp_server,
)

_FIXED_URL = "http://127.0.0.1:49999/mcp"
_TOOLS: dict[str, object] = {
    "read": {
        "name": "read", "description": "Read a value",
        "parameters": {"type": "object", "properties": {}},
    },
}


@dataclass(frozen=True)
class _Envelope:
    emulate_tools: bool = True
    tool_schemas: dict[str, object] = field(default_factory=lambda: dict(_TOOLS))
    tool_choice: None = None
    exec_plan: None = None
    review_profile: str = "default"


def _config() -> StdioPoolConfig:
    return StdioPoolConfig(
        enabled=True, mcp_tool_capture_enabled=True,
        persistent_mcp_gateway_enabled=False,
    )


def _session() -> McpToolCaptureSession:
    return McpToolCaptureSession(McpToolCaptureSpec.create(_TOOLS))


@dataclass
class _Harness:
    enabled: bool = False
    cfg: StdioPoolConfig = field(default_factory=_config)
    handle: object = field(default_factory=object)
    servers: list[McpLoopbackServer] = field(default_factory=list)
    registry: SlotMcpGatewayRegistry = field(init=False)

    def __post_init__(self) -> None:
        self.registry = SlotMcpGatewayRegistry(listener_factory=self.listener)

    def read_flags(self) -> dict[str, object]:
        return {FLAG_PERSISTENT_MCP_GATEWAY_ENABLED: self.enabled}

    def listener(
        self, session: McpToolCaptureSession, *, max_request_bytes: int,
        cancel_wait_s: float, coalesce_ms: int, gateway_epoch: int,
    ) -> McpLoopbackServer:
        server = McpLoopbackServer(
            session, max_request_bytes=max_request_bytes,
            cancel_wait_s=cancel_wait_s, coalesce_ms=coalesce_ms,
            gateway_epoch=gateway_epoch,
        )
        self.servers.append(server)
        return server

    def context(self) -> dict[str, object]:
        return {
            "mcp_config": self.cfg,
            "dynamic_config_reader": self.read_flags,
            "policy_environ": {},
            "ephemeral_listener_factory": self.listener,
        }


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    # Unstarted production servers exercise real binding and epoch properties.
    # The injected listener always presents the same URL without opening sockets.
    monkeypatch.setattr(McpLoopbackServer, "url", property(lambda _self: _FIXED_URL))
    state = _Harness()
    try:
        yield state
    finally:
        state.registry.close_slot(state.handle)
        for server in state.servers:
            server.close()


def _fingerprint(
    server: McpLoopbackServer,
    kind: Literal["persistent", "ephemeral"],
) -> RetainedFingerprint:
    return RetainedFingerprint(
        process_identity="process", process_generation=1,
        scoped_identity="session", model_id="model", effort="medium",
        cwd="/work", tools_mode="emulate", tools_digest="digest",
        gateway_endpoint=server.url, gateway_kind=kind,
        gateway_epoch=server.gateway_epoch,
    )


def _contract(fingerprint: RetainedFingerprint) -> RetainedTurnContract:
    return RetainedTurnContract(
        fingerprint=fingerprint, is_zero_canon=False, allow_retain=True,
        mcp_active=True, persistent_policy=fingerprint.gateway_kind == "persistent",
        tracker_action="delta",
    )


def test_live_enable_overrides_frozen_disabled_config(harness: _Harness) -> None:
    ctx = harness.context()
    envelope = _Envelope()

    first, _, first_spec, first_seq = build_or_reuse_turn_mcp_context(
        envelope, ctx, harness.handle, harness.registry,
    )
    harness.enabled = True
    second, _, second_spec, second_seq = build_or_reuse_turn_mcp_context(
        envelope, ctx, harness.handle, harness.registry,
    )

    assert harness.cfg.persistent_mcp_gateway_enabled is False
    assert first is not None and first_spec is not None
    assert first_spec.persistent_gateway is False
    assert first_spec.gateway_kind == "ephemeral"
    assert first_seq is None
    assert second is not None and second_spec is not None
    assert second_spec.persistent_gateway is True
    assert second_spec.gateway_kind == "persistent"
    assert second_seq == 1
    assert first_spec.gateway_epoch == first.gateway_epoch > 0
    assert second_spec.gateway_epoch == second.gateway_epoch > 0
    assert harness.registry.unbind_turn(harness.handle, second_seq, 0.0)


def test_live_disable_preserves_bound_turn_then_selects_ephemeral(
    harness: _Harness,
) -> None:
    harness.enabled = True
    ctx = harness.context()
    server, session, spec, seq = build_or_reuse_turn_mcp_context(
        _Envelope(), ctx, harness.handle, harness.registry,
    )
    assert server is not None and session is not None and spec is not None
    assert seq == 1 and spec.persistent_gateway is True
    assert server.session is session

    harness.enabled = False
    assert server.session is session
    assert spec.gateway_kind == "persistent"
    assert harness.registry.unbind_turn(harness.handle, seq, 0.0)
    second, _, second_spec, second_seq = build_or_reuse_turn_mcp_context(
        _Envelope(), ctx, harness.handle, harness.registry,
    )

    assert server.session is None
    assert not server.anomalous
    assert second is not None and second is not server
    assert second_spec is not None
    assert second_spec.persistent_gateway is False
    assert second_spec.gateway_kind == "ephemeral"
    assert second_seq is None
    assert harness.registry.active_count() == 1


def test_persistent_same_port_aba_requires_full_prompt(harness: _Harness) -> None:
    registry, handle = harness.registry, harness.handle
    first, seq = registry.acquire_and_bind(handle, _session(), harness.cfg)
    original = _fingerprint(first, "persistent")
    assert original.gateway_epoch > 0
    assert registry.unbind_turn(handle, seq, 0.0)
    reused, reuse_seq = registry.acquire_and_bind(handle, _session(), harness.cfg)
    compatible = evaluate_retained_decision(original, "sid", _contract(original))
    assert reused is first and reuse_seq == 2
    assert mismatch_reason(original, _fingerprint(reused, "persistent")) is None
    assert compatible.kind == "reuse"
    assert not compatible.require_full_prompt

    registry.close_slot(handle)
    second, second_seq = registry.acquire_and_bind(handle, _session(), harness.cfg)
    current = _fingerprint(second, "persistent")
    decision = evaluate_retained_decision(original, "sid", _contract(current))

    assert second is not first and second_seq == 1
    assert first.url == second.url == _FIXED_URL
    assert second.gateway_epoch > first.gateway_epoch
    assert original != current
    assert mismatch_reason(original, current) == "gateway_epoch_changed"
    assert decision.kind == "fresh"
    assert decision.reason == "gateway_epoch_changed"
    assert decision.require_full_prompt is True
    assert decision.retire_sid == "sid"


def _token_listener(token: str) -> Callable[..., McpLoopbackServer]:
    def listener(
        session: McpToolCaptureSession, *, max_request_bytes: int,
        cancel_wait_s: float, coalesce_ms: int, gateway_epoch: int,
    ) -> McpLoopbackServer:
        return cast(McpLoopbackServer, Mock(
            spec=McpLoopbackServer, session=session, url=_FIXED_URL,
            gateway_epoch=gateway_epoch, anomalous=False,
            auth_spec=SimpleNamespace(bearer_token=token, server_name="bridge"),
        ))
    return listener


def _gateway_spec(server: McpLoopbackServer) -> TurnMcpSessionSpec:
    return TurnMcpSessionSpec(
        mcp_url=server.url, bearer_token=server.auth_spec.bearer_token,
        server_name="bridge", persistent_gateway=True,
        gateway_kind="persistent", gateway_epoch=server.gateway_epoch,
    )


def test_registry_switch_at_same_endpoint_retires_and_replays() -> None:
    handle = SimpleNamespace(slot_id="resident-1", generation=1)
    reg1 = SlotMcpGatewayRegistry(listener_factory=_token_listener("tok-a"))
    reg2 = SlotMcpGatewayRegistry(listener_factory=_token_listener("tok-b"))
    driver = lifecycle.MuseRetainingDriver()
    ctx: dict[str, object] = {"conversation_key": "chat-1"}
    try:
        with (
            patch.object(lifecycle, "uuid7", side_effect=["sid-1", "sid-2"]),
            patch.object(MuseMspDriver, "prepare_turn", return_value=True) as start,
            patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True) as leave,
            patch.object(MuseMspDriver, "encode_turn", return_value=b"full") as encode,
        ):
            first, _ = reg1.acquire_and_bind(handle, _session(), _config())
            with TurnWireSessionScope.bind(_gateway_spec(first)):
                assert driver.prepare_turn(handle, ctx)
                assert driver.perform_turn_teardown(handle, ctx)
            reg1.close_slot(handle)
            second, _ = reg2.acquire_and_bind(handle, _session(), _config())
            _assert_registry_switch(first, second)
            ctx.update(tracker_action="delta", _full_prompt_fallback="full replay")
            with TurnWireSessionScope.bind(_gateway_spec(second)):
                assert driver.prepare_turn(handle, ctx)
                assert driver.encode_turn("delta", ctx) == b"full"
            assert start.call_count == 2
            assert start.call_args_list[1].args[1]["_msp_session_id"] == "sid-2"
            leave.assert_called_once_with(handle, {**ctx, "_msp_session_id": "sid-1", "_muse_require_full_prompt": False}, 5.0)
            assert encode.call_args is not None
            assert encode.call_args.args[0] == "full replay"
    finally:
        reg1.close_slot(handle)
        reg2.close_slot(handle)


def _assert_registry_switch(
    first: McpLoopbackServer, second: McpLoopbackServer,
) -> None:
    assert first.url == second.url == _FIXED_URL
    assert first.auth_spec.bearer_token == "tok-a"
    assert second.auth_spec.bearer_token == "tok-b"
    assert second.gateway_epoch > first.gateway_epoch > 0
    original = _fingerprint(first, "persistent")
    current = _fingerprint(second, "persistent")
    assert mismatch_reason(original, current) == "gateway_epoch_changed"
    decision = evaluate_retained_decision(original, "sid-1", _contract(current))
    assert decision.kind == "fresh"
    assert decision.reason == "gateway_epoch_changed"
    assert decision.retire_sid == "sid-1"
    assert decision.require_full_prompt is True


def test_ephemeral_same_port_aba_forbids_reuse(harness: _Harness) -> None:
    first = create_ephemeral_mcp_server(
        _session(), harness.cfg, listener_factory=harness.listener,
    )
    first.close()

    second = create_ephemeral_mcp_server(
        _session(), harness.cfg, listener_factory=harness.listener,
    )
    original = _fingerprint(first, "ephemeral")
    current = _fingerprint(second, "ephemeral")
    decision = evaluate_retained_decision(original, "sid", _contract(current))

    assert first.url == second.url == _FIXED_URL
    assert second.gateway_epoch > first.gateway_epoch > 0
    assert mismatch_reason(original, current) == "gateway_epoch_changed"
    assert decision.kind == "fresh"
    assert decision.reason == "ephemeral_mcp_forbidden"
    assert decision.require_full_prompt is True
    assert decision.leave_after_turn is True
    assert decision.retire_sid == "sid"
    persistent = replace(current, gateway_kind="persistent")
    assert evaluate_retained_decision(
        persistent, "sid", _contract(persistent),
    ).kind == "reuse"


def test_gateway_epochs_are_immutable(harness: _Harness) -> None:
    server, _, spec, _ = build_or_reuse_turn_mcp_context(
        _Envelope(), harness.context(), harness.handle, harness.registry,
    )
    assert server is not None and spec is not None
    epoch = server.gateway_epoch
    assert spec.gateway_epoch == epoch > 0

    with pytest.raises(AttributeError):
        setattr(server, "gateway_epoch", 999)
    with pytest.raises((FrozenInstanceError, AttributeError)):
        setattr(spec, "gateway_epoch", 999)

    assert server.gateway_epoch == epoch
    assert spec.gateway_epoch == epoch
