"""Auth contracts for the claude-p HTTP reserve route."""

from __future__ import annotations

import http.client
import json
from types import SimpleNamespace
from typing import Any

import pytest

from core.transport_credentials import credential_ready
from adapters.passthrough_adapter import PassthroughAdapter
from core import passthrough_facade as facade
from core.http_post_routing import PostRoute
from core.routing_contract import RouteSpec
from tests.test_sonnet_bridge_failover import (
    BRIDGE_KEY,
    SONNET,
    _agy_missing,
    _gateway,
    _go_json_ok,
    _post,
    _resident_error,
    isolated_runtime,  # noqa: F401
)
from tests.transport_wire_support import RecordingUpstream


def _auth_response(upstream: RecordingUpstream, handler: Any, _body: bytes) -> None:
    expected = f"Bearer {BRIDGE_KEY}"
    if handler.headers.get("Authorization") != expected:
        upstream.json(
            handler,
            {"error": {"message": "unauthorized", "type": "auth_error"}},
            status=401,
        )
        return
    upstream.json(
        handler,
        {"id": "auth-ok", "object": "chat.completion", "choices": []},
    )


def _raw_post(port: int, authorization: str | None) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Content-Type": "application/json"}
    if authorization is not None:
        headers["Authorization"] = authorization
    try:
        connection.request("POST", "/v1/chat/completions", body=b"{}", headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def test_loopback_upstream_requires_exact_bearer() -> None:
    with RecordingUpstream() as upstream:
        upstream.respond = lambda handler, body: _auth_response(upstream, handler, body)
        for authorization in (None, "Bearer wrong-claude-p-key"):
            status, raw = _raw_post(upstream.port, authorization)
            assert status == 401
            assert json.loads(raw) == {
                "error": {"message": "unauthorized", "type": "auth_error"}
            }


def test_failover_forwards_claude_p_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_P_BRIDGE_KEY", BRIDGE_KEY)

    def resident_502(_ctx: Any, _sse: Any) -> Any:
        raise _resident_error(502, "resident_dispatch_failed")

    with _gateway(monkeypatch, resident_502, _auth_response, _agy_missing, _go_json_ok) as (
        port,
        bridge_up,
        agy_up,
        go_up,
    ):
        status, _headers, raw = _post(port, "/v1/chat/completions", SONNET)
    assert status == 200 and b"auth-ok" in raw
    assert bridge_up.post_count == 1 and agy_up.post_count == 0 and go_up.post_count == 0
    sent = dict(bridge_up.requests[0].headers)
    assert sent["Authorization"] == f"Bearer {BRIDGE_KEY}"


def test_missing_claude_p_key_is_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_P_BRIDGE_KEY", raising=False)
    config = {"kind": "passthrough", "base_url": "http://127.0.0.1:19881/v1",
              "api_key_env": "CLAUDE_P_BRIDGE_KEY", "enabled": True, "max_concurrent": 1}
    catalog = {"models": {SONNET: {"id": SONNET, "backend": "claude-p-bridge-http"}}, "order": [SONNET]}
    adapter = PassthroughAdapter("claude-p-bridge-http", config, lambda: catalog)
    host = SimpleNamespace(
        BACKENDS={"claude-p-bridge-http": adapter}, PassthroughAdapter=PassthroughAdapter,
        RESILIENCE=SimpleNamespace(snapshot=lambda _ids: {"backends": {"claude-p-bridge-http": {"state": "CLOSED"}}}),
    )
    route = PostRoute(
        ingress=SimpleNamespace(host=host), request={}, model_id=SONNET,
        raw_model=SONNET, model_len=len(SONNET), model={"id": SONNET},
    )
    spec = RouteSpec(route_id="claude-p-bridge-http", backend="claude-p-bridge-http", weight=0, priority=15)
    assert not credential_ready(config, env={})
    assert not facade._eligible(route, spec, {"model": SONNET})
    adapter.shutdown()
