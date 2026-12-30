"""Hardening MCP-шлюза Codex: flat-схемы, resources/*, поздние вызовы, GET/DELETE, Zero-Canon."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false
import http.client
import json
from collections.abc import Callable, Mapping
from types import SimpleNamespace
from typing import Any, override

import pytest

from core.stdio_resident.mcp_capture_server import McpLoopbackServer
from core.stdio_resident.mcp_tool_capture import (
    McpRpcResponse,
    McpToolCaptureSession,
    McpToolCaptureSpec,
    openai_schemas_to_mcp_tools,
)
from core.stdio_resident.slot_mcp_gateway import SlotMcpGatewayRegistry, build_or_reuse_turn_mcp_context

_PARAMS: dict[str, Any] = {
    "type": "object",
    "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}},
    "required": ["path"],
    "additionalProperties": False,
}
_WRAPPED: dict[str, Any] = {
    "type": "function",
    "function": {"name": "read_file", "description": "Read a file", "parameters": _PARAMS},
}
_SCHEMAS: dict[str, Any] = {"read_file": _WRAPPED}


def _rpc(method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": 7, "method": method}
    if params is not None:
        payload["params"] = dict(params)
    return payload


def _tool_call() -> dict[str, Any]:
    return _rpc("tools/call", {"name": "read_file", "arguments": {"path": "a.txt"}})


def _session() -> McpToolCaptureSession:
    return McpToolCaptureSession(McpToolCaptureSpec.create(_SCHEMAS))


def _request(
    srv: McpLoopbackServer,
    method: str,
    *,
    token: str | None = None,
    path: str | None = None,
    payload: Mapping[str, Any] | None = None,
) -> tuple[int, str | None, bytes]:
    """Один HTTP-запрос к loopback-серверу: (status, Allow, body)."""
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5.0)
    try:
        conn.request(method, path or srv.auth_spec.capability_path, body=body, headers=headers)
        resp = conn.getresponse()
        return (resp.status, resp.getheader("Allow"), resp.read())
    finally:
        conn.close()


class _HookedSession(McpToolCaptureSession):
    """Сессия с хуком сразу после обработки RPC (детерминированная гонка со swap)."""

    def __init__(self, spec: McpToolCaptureSpec) -> None:
        super().__init__(spec)
        self.after_rpc: Callable[[], None] | None = None

    @override
    def handle_rpc_request(self, payload: Mapping[str, Any]) -> McpRpcResponse:
        resp = super().handle_rpc_request(payload)
        if self.after_rpc is not None:
            self.after_rpc()
        return resp


def test_flat_schema_preserves_properties_and_required() -> None:
    flat = {"name": "read_file", "description": "Read a file", **_PARAMS}
    for raw in (flat, _WRAPPED):
        tools = openai_schemas_to_mcp_tools({"read_file": raw})
        assert tools == [{"name": "read_file", "description": "Read a file", "inputSchema": _PARAMS}]
    # Без "type": схема распознаётся по "properties", а имя берётся из ключа.
    untyped = {"properties": {"q": {"type": "string"}}, "required": ["q"]}
    tool = openai_schemas_to_mcp_tools({"search": untyped})[0]
    assert tool["name"] == "search"
    assert tool["inputSchema"] == {**untyped, "type": "object"}


def test_resources_list_and_templates_list_supported() -> None:
    sess = _session()
    expected: dict[str, dict[str, Any]] = {
        "resources/list": {"resources": []},
        "resources/templates/list": {"resourceTemplates": []},
    }
    for method, result in expected.items():
        resp = sess.handle_rpc_request(_rpc(method))
        assert resp.http_status == 200
        assert resp.body == {"jsonrpc": "2.0", "id": 7, "result": result}
        assert resp.captured_tool_call is False
    assert not sess.has_captured_calls()


def test_close_turn_and_swap_session_reject_late_tool_call() -> None:
    sess1, sess2 = _session(), _session()
    srv = McpLoopbackServer(sess1)
    try:
        assert sess1.handle_rpc_request(_tool_call()).captured_tool_call is True
        srv.swap_session(sess2)
        late = sess1.handle_rpc_request(_tool_call())
        assert late.http_status == 200
        assert late.captured_tool_call is False
        assert late.body is not None
        assert late.body["error"] == {"code": -32000, "message": "turn capture session closed"}
        # Уже перехваченное прошлым ходом сохраняется, новый ход остаётся чистым.
        assert len(sess1.snapshot_captured_calls()) == 1
        assert sess2.snapshot_captured_calls() == []
        assert not srv.captured_event.is_set()
        # Повторная привязка той же сессии её не закрывает.
        srv.swap_session(sess2)
        assert sess2.handle_rpc_request(_tool_call()).captured_tool_call is True
        # Отвязка хода тоже закрывает сессию.
        srv.swap_session(None)
        unbound = sess2.handle_rpc_request(_tool_call())
        assert unbound.body is not None
        assert unbound.body["error"]["code"] == -32000
    finally:
        srv.close()


def test_inflight_capture_does_not_wake_swapped_in_turn() -> None:
    sess1 = _HookedSession(McpToolCaptureSpec.create(_SCHEMAS))
    sess2 = _session()
    srv = McpLoopbackServer(sess1, cancel_wait_s=0.1)
    sess1.after_rpc = lambda: srv.swap_session(sess2)
    try:
        _ = srv.start()
        status, _allow, _body = _request(
            srv, "POST", token=srv.auth_spec.bearer_token, payload=_tool_call()
        )
        assert status == 200
        assert len(sess1.snapshot_captured_calls()) == 1
        assert sess2.snapshot_captured_calls() == []
        assert not srv.captured_event.is_set()
    finally:
        srv.close()


def test_swap_closes_old_before_new_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    sess1, sess2 = _session(), _session()
    srv = McpLoopbackServer(sess1)
    session_cls = type(sess1)
    real_close_turn = session_cls.close_turn
    seen: list[tuple[bool, bool, bool]] = []

    def spy(self: Any) -> None:
        before = srv.session is sess1
        real_close_turn(self)
        seen.append((self is sess1, before, srv.session is sess1))

    monkeypatch.setattr(session_cls, "close_turn", spy)
    try:
        srv.swap_session(sess2)
        # Exactly one close, on the old session, while the old session was still the visible one.
        assert seen == [(True, True, True)]
        assert srv.session is sess2
    finally:
        srv.close()


def test_old_handler_waits_on_its_own_release_event_after_swap() -> None:
    sess1, sess2 = _session(), _session()
    srv = McpLoopbackServer(sess1, cancel_wait_s=0.0)
    try:
        rel1 = srv.signal_captured(sess1)
        assert rel1 is not None
        assert rel1.is_set() is False
        srv.swap_session(sess2)
        # The old waiter is unblocked at once; the new turn starts unreleased.
        assert rel1.is_set() is True
        assert srv.wait_for_release() is False
        assert not srv.captured_event.is_set()
        # A late signal from the old session must not touch the new turn.
        assert srv.signal_captured(sess1) is None
        assert not srv.captured_event.is_set()
        rel2 = srv.signal_captured(sess2)
        assert rel2 is not None
        assert rel2 is not rel1
        assert rel2.is_set() is False
        srv.release_turn()
        assert rel2.is_set() is True
    finally:
        srv.close()


def test_post_admitted_before_swap_never_dispatches_to_new_session(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from contextlib import closing
    from http.client import HTTPConnection

    from core.stdio_resident.mcp_capture_server import _McpHandler  # pyright: ignore[reportPrivateUsage]
    sess1, sess2 = _session(), _session()
    srv = McpLoopbackServer(sess1, cancel_wait_s=0.1)
    real_payload = _McpHandler._payload  # pyright: ignore[reportPrivateUsage]
    real_verify = McpLoopbackServer.verify_auth
    paths: list[str] = []
    swaps: list[bool] = []

    def recording_verify(self: McpLoopbackServer, path: str, authorization: str | None) -> tuple[bool, int]:
        paths.append(path)
        return real_verify(self, path, authorization)

    def swapping_payload(self: _McpHandler) -> dict[str, object] | None:
        if not swaps:
            swaps.append(True)
            srv.swap_session(sess2)
        return real_payload(self)

    monkeypatch.setattr(McpLoopbackServer, "verify_auth", recording_verify)
    monkeypatch.setattr(_McpHandler, "_payload", swapping_payload)
    rpc = _tool_call()
    try:
        _ = srv.start()
        assert _request(srv, "DELETE", token=srv.auth_spec.bearer_token)[0] == 204  # records the valid path
        headers = {"Authorization": f"Bearer {srv.auth_spec.bearer_token}", "Content-Type": "application/json"}
        with closing(HTTPConnection("127.0.0.1", srv._port, timeout=5)) as conn:  # pyright: ignore[reportPrivateUsage]
            conn.request("POST", paths[0], body=json.dumps(rpc).encode(), headers=headers)
            resp = conn.getresponse()
            status, decoded = resp.status, json.loads(resp.read())
        assert (swaps, status, decoded["error"]["code"]) == ([True], 200, -32000)
        assert sess1.snapshot_captured_calls() == [] and sess2.snapshot_captured_calls() == []
        assert not srv.captured_event.is_set()
    finally:
        srv.close()


def test_http_get_405_and_delete_204_with_auth() -> None:
    srv = McpLoopbackServer(_session())
    try:
        _ = srv.start()
        token = srv.auth_spec.bearer_token
        status, allow, _body = _request(srv, "GET", token=token)
        assert (status, allow) == (405, "POST, DELETE")
        assert _request(srv, "DELETE", token="wrong")[0] == 401
        assert _request(srv, "DELETE")[0] == 401
        assert _request(srv, "DELETE", token=token, path="/mcp/wrong")[0] == 403
        status, _allow, body = _request(srv, "DELETE", token=token)
        assert (status, body) == (204, b"")
    finally:
        srv.close()


@pytest.mark.parametrize(
    ("envelope_extra", "ctx_extra"),
    [
        ({"is_zero_canon": True}, {}),
        ({"review_profile": "Zero-Canon"}, {}),
        ({}, {"is_zero_canon": True}),
    ],
)
def test_zero_canon_never_starts_ephemeral_mcp_server(
    envelope_extra: dict[str, Any], ctx_extra: dict[str, Any]
) -> None:
    created: list[McpLoopbackServer] = []

    def factory(session: McpToolCaptureSession, **kwargs: Any) -> McpLoopbackServer:
        srv = McpLoopbackServer(session, **kwargs)
        created.append(srv)
        return srv

    base: dict[str, Any] = {"emulate_tools": True, "exec_plan": None, "tool_schemas": _SCHEMAS, "tool_choice": "auto"}
    cfg = SimpleNamespace(
        mcp_tool_capture_enabled=True, suppress_builtin_tools_enabled=True, clean_cli_home_enabled=False
    )
    ctx: dict[str, Any] = {
        "mcp_config": cfg,
        "persistent_mcp_gateway_enabled": False,
        "ephemeral_listener_factory": factory,
    }
    registry = SlotMcpGatewayRegistry(listener_factory=factory)
    try:
        zero_env = SimpleNamespace(**base, **envelope_extra)
        for handle in (None, object()):
            result = build_or_reuse_turn_mcp_context(zero_env, {**ctx, **ctx_extra}, handle, registry)
            assert result == (None, None, None, None)
        assert created == []
        assert registry.active_count() == 0
        # Контроль: тот же envelope без Zero-Canon действительно создаёт сервер.
        control = build_or_reuse_turn_mcp_context(SimpleNamespace(**base), ctx, None, registry)
        assert len(created) == 1
        assert control[0] is created[0]
    finally:
        for srv in created:
            srv.close()
