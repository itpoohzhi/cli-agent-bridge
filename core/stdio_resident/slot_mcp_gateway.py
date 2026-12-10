"""Persistent slot-scoped MCP gateway (W1-C1, M-MOD-I4)."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from core.stdio_resident.config import StdioPoolConfig, clean_cli_home_enabled, mcp_tool_capture_enabled, suppress_builtin_tools_enabled
from core.stdio_resident.gateway_policy import GatewayPolicyInputs, snapshot_effective_gateway_policy
from core.stdio_resident.mcp_capture_server import McpLoopbackServer, TurnMcpSessionSpec
from core.stdio_resident.mcp_tool_capture import McpToolCaptureSession, McpToolCaptureSpec, openai_schemas_to_mcp_tools
from core.tool_mode import ToolMode, resolve_tool_mode


def compute_tool_schemas_digest(tool_schemas: Mapping[str, Any], server_name: str = "bridge") -> str:
    """Deterministic SHA-256 hex digest of canonical sorted MCP tool schemas."""
    tools = openai_schemas_to_mcp_tools(tool_schemas)
    ordered = sorted(tools, key=lambda t: str(t.get("name", "")))
    canon = json.dumps({"server_name": server_name, "tools": ordered}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _cfg_bool(cfg: Any, attr: str, ctx_val: Any, fallback: Callable[[], bool]) -> bool:
    """Read a boolean flag: explicit cfg attribute wins, then ctx value, then module default."""
    if cfg is not None:
        v = getattr(cfg, attr, None)
        if v is not None:
            return bool(v)
    if ctx_val is not None:
        return bool(ctx_val)
    return bool(fallback())


def _start_mcp_server(
    session: McpToolCaptureSession,
    cfg: Any,
    epoch: int,
    listener_factory: Callable[..., McpLoopbackServer] | None = None,
) -> McpLoopbackServer:
    max_bytes = int(getattr(cfg, "mcp_max_request_bytes", 1048576))
    cancel_wait = float(getattr(cfg, "mcp_cancel_wait_s", 2.0))
    coalesce = int(getattr(cfg, "mcp_coalesce_ms", 25))
    if listener_factory is not None:
        return listener_factory(session, max_request_bytes=max_bytes, cancel_wait_s=cancel_wait, coalesce_ms=coalesce, gateway_epoch=epoch)
    return McpLoopbackServer(session, max_request_bytes=max_bytes, cancel_wait_s=cancel_wait, coalesce_ms=coalesce, gateway_epoch=epoch).start()


class _EphemeralEpochCounter:
    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._next_epoch: int = 0

    def next_epoch(self) -> int:
        with self._lock:
            self._next_epoch += 1
            return self._next_epoch


_EPHEMERAL_EPOCHS = _EphemeralEpochCounter()


def create_ephemeral_mcp_server(
    session: McpToolCaptureSession,
    cfg: Any,
    *,
    listener_factory: Callable[..., McpLoopbackServer] | None = None,
) -> McpLoopbackServer:
    epoch = _EPHEMERAL_EPOCHS.next_epoch()
    return _start_mcp_server(session, cfg, epoch, listener_factory)


@dataclass(slots=True)
class _SlotGatewayEntry:
    server: McpLoopbackServer
    turn_seq: int = 0
    active_turn_seq: int | None = None


class SlotMcpGatewayRegistry:
    """Single owner of per-handle slot gateway state (M-MOD-I4)."""

    def __init__(self, *, listener_factory: Callable[..., McpLoopbackServer] | None = None) -> None:
        self._entries: dict[int, _SlotGatewayEntry] = {}
        self._lock: threading.Lock = threading.Lock()
        self._next_gateway_epoch: int = 0
        self._listener_factory: Callable[..., McpLoopbackServer] | None = listener_factory

    def acquire_and_bind(self, handle: object, session: McpToolCaptureSession, cfg: Any) -> tuple[McpLoopbackServer, int]:
        key = id(handle)
        stale: _SlotGatewayEntry | None = None
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and not entry.server.anomalous:
                entry.turn_seq += 1
                entry.active_turn_seq = entry.turn_seq
                entry.server.swap_session(session)
                return (entry.server, entry.turn_seq)
            if entry is not None:
                stale = self._entries.pop(key, None)
            self._next_gateway_epoch += 1
            epoch = self._next_gateway_epoch
        if stale is not None:
            stale.server.close()
        srv = _start_mcp_server(session, cfg, epoch, self._listener_factory)
        with self._lock:
            self._entries[key] = _SlotGatewayEntry(server=srv, turn_seq=1, active_turn_seq=1)
        return (srv, 1)

    def unbind_turn(self, handle: object, turn_seq: int, drain_timeout_s: float) -> bool:
        key = id(handle)
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            return True
        entry.server.release()
        drained = entry.server.wait_inflight_zero(drain_timeout_s)
        with self._lock:
            if entry.active_turn_seq == turn_seq:
                entry.active_turn_seq = None
                entry.server.swap_session(None)
        if not drained or entry.server.anomalous:
            self.close_slot(handle)
            return False
        return True

    def close_slot(self, handle: object) -> None:
        key = id(handle)
        with self._lock:
            entry = self._entries.pop(key, None)
        if entry is not None:
            entry.server.close()

    def close_for_handle(self, handle: object) -> None:
        self.close_slot(handle)

    def is_anomalous(self, handle: object) -> bool:
        key = id(handle)
        with self._lock:
            entry = self._entries.get(key)
        return entry is not None and entry.server.anomalous

    def active_count(self) -> int:
        with self._lock:
            return len(self._entries)


_DEFAULT_REGISTRY = SlotMcpGatewayRegistry()


def default_slot_mcp_registry() -> SlotMcpGatewayRegistry:
    return _DEFAULT_REGISTRY


def close_slot_mcp_gateway(handle: object) -> None:
    _DEFAULT_REGISTRY.close_slot(handle)


def is_zero_canon_envelope(envelope: Any) -> bool:
    if bool(getattr(envelope, "is_zero_canon", False)):
        return True
    return str(getattr(envelope, "review_profile", "") or "").lower().startswith("zero")


def _build_spec(srv: McpLoopbackServer, flags: tuple[bool, bool, bool], schemas: Mapping[str, Any], digest: str) -> TurnMcpSessionSpec:
    suppress_on, clean_on, persistent = flags
    return TurnMcpSessionSpec(
        mcp_url=srv.url,
        bearer_token=srv.auth_spec.bearer_token,
        server_name=srv.auth_spec.server_name,
        suppress_host_tools=suppress_on,
        emulate_tools=True,
        clean_cli_home=clean_on,
        allowed_tool_names=frozenset(schemas.keys()),
        tool_schemas_digest=digest,
        persistent_gateway=persistent,
        gateway_kind="persistent" if persistent else "ephemeral",
        gateway_epoch=srv.gateway_epoch,
    )


def build_or_reuse_turn_mcp_context(
    envelope: Any,
    ctx: Mapping[str, Any],
    handle: object | None = None,
    registry: SlotMcpGatewayRegistry | None = None,
) -> tuple[McpLoopbackServer | None, McpToolCaptureSession | None, TurnMcpSessionSpec | None, int | None]:
    exec_plan = getattr(envelope, "exec_plan", None)
    if getattr(exec_plan, "execution_mode", None) == "server" or not bool(getattr(envelope, "emulate_tools", False)):
        return (None, None, None, None)
    cfg = ctx.get("mcp_config")
    schemas = cast(Mapping[str, Any], getattr(envelope, "tool_schemas", None) or {})
    mcp_on = _cfg_bool(cfg, "mcp_tool_capture_enabled", ctx.get("mcp_on"), mcp_tool_capture_enabled)
    suppress_on = _cfg_bool(cfg, "suppress_builtin_tools_enabled", ctx.get("suppress_host_tools"), suppress_builtin_tools_enabled)
    clean_on = _cfg_bool(cfg, "clean_cli_home_enabled", ctx.get("clean_cli_home"), clean_cli_home_enabled)
    if not (mcp_on and schemas and resolve_tool_mode(schemas, getattr(envelope, "tool_choice", None)) is ToolMode.EMULATE):
        if suppress_on:
            return (None, None, TurnMcpSessionSpec(suppress_host_tools=True, emulate_tools=True, clean_cli_home=clean_on, gateway_kind="none", gateway_epoch=0), None)
        return (None, None, None, None)
    cfg_eff = cfg if cfg is not None else StdioPoolConfig.from_env()
    digest = compute_tool_schemas_digest(schemas)
    sess = McpToolCaptureSession(McpToolCaptureSpec.create(schemas, tool_mode=ToolMode.EMULATE))
    is_zc = is_zero_canon_envelope(envelope) or bool(ctx.get("is_zero_canon", False))
    ctx_ov = ctx.get("persistent_mcp_gateway_enabled")
    cfg_val = getattr(cfg, "persistent_mcp_gateway_enabled", None) if cfg is not None else None
    inputs = GatewayPolicyInputs(is_zero_canon=is_zc, ctx_override=None if ctx_ov is None else bool(ctx_ov), cfg_value=None if cfg_val is None else bool(cfg_val), cfg_is_frozen_pool=isinstance(cfg, StdioPoolConfig))
    policy = snapshot_effective_gateway_policy(inputs, dynamic_config_reader=ctx.get("dynamic_config_reader"), environ=ctx.get("policy_environ"))
    if policy.effective_persistent and handle is not None:
        reg = registry if registry is not None else _DEFAULT_REGISTRY
        srv, turn_seq = reg.acquire_and_bind(handle, sess, cfg_eff)
        return (srv, sess, _build_spec(srv, (suppress_on, clean_on, True), schemas, digest), turn_seq)
    srv = create_ephemeral_mcp_server(sess, cfg_eff, listener_factory=ctx.get("ephemeral_listener_factory"))
    return (srv, sess, _build_spec(srv, (suppress_on, clean_on, False), schemas, digest), None)
