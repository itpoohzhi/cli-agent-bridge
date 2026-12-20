"""Auth contracts for the claude-p HTTP reserve route."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
from typing import Any

import pytest

from core.transport_credentials import credential_ready
from tests.test_sonnet_bridge_failover import (
    BRIDGE_KEY,
    HUB_KEY,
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


def test_auth_double_rejects_missing_and_wrong_bearer() -> None:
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
    assert HUB_KEY != BRIDGE_KEY

    def resident_502(_ctx: Any, _sse: Any) -> Any:
        raise _resident_error(502, "resident_dispatch_failed")

    with _gateway(
        monkeypatch, resident_502, _auth_response, _agy_missing, _go_json_ok
    ) as (
        port,
        bridge_up,
        agy_up,
        go_up,
    ):
        status, _headers, raw = _post(port, "/v1/chat/completions", SONNET)
    assert status == 200 and b"auth-ok" in raw
    assert (
        bridge_up.post_count == 1 and agy_up.post_count == 0 and go_up.post_count == 0
    )
    sent = dict(bridge_up.requests[0].headers)
    assert sent["Authorization"] == f"Bearer {BRIDGE_KEY}"
    assert HUB_KEY not in sent["Authorization"]


def test_gateway_upstream_401_does_not_succeed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_P_BRIDGE_KEY", "wrong-key-for-upstream")

    def resident_502(_ctx: Any, _sse: Any) -> Any:
        raise _resident_error(502, "resident_dispatch_failed")

    with _gateway(
        monkeypatch, resident_502, _auth_response, _agy_missing, _go_json_ok
    ) as (
        port,
        bridge_up,
        agy_up,
        _go_up,
    ):
        status, _headers, raw = _post(port, "/v1/chat/completions", SONNET)
    assert status == 503 and bridge_up.post_count == 1 and agy_up.post_count == 1
    assert b"auth-ok" not in raw


def test_missing_claude_p_key_is_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    config = {
        "kind": "passthrough",
        "base_url": "http://127.0.0.1:9881/v1",
        "allow_base_url": [
            {"scheme": "http", "host": "127.0.0.1", "port": 9881, "path_prefix": "/v1"}
        ],
        "api_key_env": "CLAUDE_P_BRIDGE_KEY",
        "enabled": True,
        "max_concurrent": 1,
    }
    assert credential_ready(config, env={"CLAUDE_P_BRIDGE_KEY": BRIDGE_KEY}) is True
    assert credential_ready(config, env={}) is False
    monkeypatch.delenv("CLAUDE_P_BRIDGE_KEY", raising=False)

    def resident_502(_ctx: Any, _sse: Any) -> Any:
        raise _resident_error(502, "resident_dispatch_failed")

    with _gateway(
        monkeypatch, resident_502, _auth_response, _agy_missing, _go_json_ok
    ) as (
        port,
        bridge_up,
        agy_up,
        _go_up,
    ):
        status, _headers, _raw = _post(port, "/v1/chat/completions", SONNET)
    assert bridge_up.post_count == 0 and agy_up.post_count == 1 and status == 503


def test_yaml_and_fleet_api_key_env_parity() -> None:
    import yaml

    from core.fleet_compiler import compile_fleet

    root = Path(__file__).resolve().parents[1]
    assert not (root / "providers.d/claude-p-bridge-http.yaml").exists()
    with (root / "providers.d/agy.yaml").open(encoding="utf-8") as stream:
        agy_yaml = yaml.safe_load(stream)
    fleet = json.loads((root / "fleet.json").read_text(encoding="utf-8"))
    compiled = compile_fleet()
    for backends in (fleet["backends"], compiled["backends"]):
        assert "claude-p-bridge-http" not in backends
        assert backends["claude-p"]["kind"] == "stdio_resident"
        # Single-bridge: agy — нативный резидентный транспорт хаба, без bridge/api_key_env.
        assert backends["agy"]["kind"] == "agy"
        assert "api_key_env" not in backends["agy"]
        assert "base_url" not in backends["agy"]
    assert agy_yaml["kind"] == "agy"
    assert "bridge" not in agy_yaml["transport"]
    assert agy_yaml["transport"]["direct"]["type"] == "cli"
