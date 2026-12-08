"""Tests for slot-scoped MCP gateway (W1-C1)."""

from __future__ import annotations

import json
import unittest
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

from core.stdio_resident.slot_mcp_gateway import (
    SlotMcpGatewayRegistry,
    build_or_reuse_turn_mcp_context,
    close_slot_mcp_gateway,
    compute_tool_schemas_digest,
    default_slot_mcp_registry,
    is_zero_canon_envelope,
)


def _make_schemas() -> dict[str, Any]:
    return {
        "alpha": {"type": "function", "function": {"name": "alpha", "description": "a", "parameters": {"type": "object", "properties": {}, "required": []}}},
        "beta": {"type": "function", "function": {"name": "beta", "description": "b", "parameters": {"type": "object", "properties": {}, "required": []}}},
    }


def _post_json(url: str, payload: dict[str, Any], token: str) -> tuple[int, bytes]:
    req = Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Authorization": token, "Content-Type": "application/json"}, method="POST")
    with urlopen(req, timeout=5.0) as resp:
        return (resp.status, resp.read())


class _FakeEnvelope:
    def __init__(self, schemas: dict[str, Any], tool_choice: str = "auto", is_zero_canon: bool = False, review_profile: str = "") -> None:
        self.exec_plan = type("P", (), {"execution_mode": "local"})()
        self.emulate_tools = True
        self.tool_schemas = schemas
        self.tool_choice = tool_choice
        self.is_zero_canon = is_zero_canon
        self.review_profile = review_profile


class _FakeCfg:
    def __init__(self, persistent: bool = False) -> None:
        self.mcp_max_request_bytes = 1048576
        self.mcp_cancel_wait_s = 2.0
        self.mcp_coalesce_ms = 25
        self.persistent_mcp_gateway_enabled = persistent
        self.mcp_tool_capture_enabled = True
        self.suppress_builtin_tools_enabled = False
        self.clean_cli_home_enabled = False


class TestSlotMcpGateway(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = SlotMcpGatewayRegistry()
        self.handle = object()

    def tearDown(self) -> None:
        close_slot_mcp_gateway(self.handle)
        self.registry.close_for_handle(self.handle)

    def test_reuse_url_and_token_across_turns(self) -> None:
        schemas = _make_schemas()
        cfg = _FakeCfg(persistent=True)
        ctx = {"mcp_on": True, "suppress_host_tools": False, "clean_cli_home": False, "mcp_config": cfg}
        env1 = _FakeEnvelope(schemas)
        srv1, sess1, spec1, seq1 = build_or_reuse_turn_mcp_context(env1, ctx, self.handle, self.registry)
        self.assertIsNotNone(srv1)
        self.assertIsNotNone(sess1)
        self.assertIsNotNone(spec1)
        self.assertEqual(seq1, 1)
        self.assertTrue(spec1.persistent_gateway)
        url1 = srv1.url
        token1 = spec1.bearer_token
        env2 = _FakeEnvelope(schemas)
        srv2, sess2, spec2, seq2 = build_or_reuse_turn_mcp_context(env2, ctx, self.handle, self.registry)
        self.assertIs(srv2, srv1)
        self.assertEqual(seq2, 2)
        self.assertEqual(srv2.url, url1)
        self.assertEqual(spec2.bearer_token, token1)
        self.assertTrue(spec2.persistent_gateway)
        body1 = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "alpha", "arguments": {}}}
        status1, raw1 = _post_json(url1, body1, f"Bearer {token1}")
        self.assertEqual(status1, 200)
        self.assertEqual(srv1.inflight_requests, 0)
        body2 = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "beta", "arguments": {}}}
        status2, raw2 = _post_json(url1, body2, f"Bearer {token1}")
        self.assertEqual(status2, 200)
        self.assertFalse(srv1.anomalous)

    def test_unbind_turn_anomalous_recreate(self) -> None:
        schemas = _make_schemas()
        cfg = _FakeCfg(persistent=True)
        ctx = {"mcp_on": True, "suppress_host_tools": False, "clean_cli_home": False, "mcp_config": cfg}
        env = _FakeEnvelope(schemas)
        srv, sess, spec, seq = build_or_reuse_turn_mcp_context(env, ctx, self.handle, self.registry)
        self.assertEqual(seq, 1)
        drained = self.registry.unbind_turn(self.handle, 1, 2.0)
        self.assertTrue(drained)
        body = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "alpha", "arguments": {}}}
        status, raw = _post_json(srv.url, body, f"Bearer {spec.bearer_token}")
        self.assertEqual(status, 200)
        parsed = json.loads(raw.decode("utf-8"))
        self.assertEqual(parsed.get("error", {}).get("code"), -32000)
        self.assertTrue(srv.anomalous)
        old_port = srv.port
        env2 = _FakeEnvelope(schemas)
        srv2, sess2, spec2, seq2 = build_or_reuse_turn_mcp_context(env2, ctx, self.handle, self.registry)
        self.assertNotEqual(srv2.port, old_port)
        self.assertEqual(seq2, 1)
        self.assertFalse(srv2.anomalous)

    def test_compute_tool_schemas_digest_order_independent(self) -> None:
        schemas_a = {"alpha": _make_schemas()["alpha"], "beta": _make_schemas()["beta"]}
        schemas_b = {"beta": _make_schemas()["beta"], "alpha": _make_schemas()["alpha"]}
        d1 = compute_tool_schemas_digest(schemas_a)
        d2 = compute_tool_schemas_digest(schemas_b)
        self.assertEqual(d1, d2)
        self.assertEqual(len(d1), 64)
        schemas_c = {"alpha": {"type": "function", "function": {"name": "alpha", "description": "changed", "parameters": {"type": "object", "properties": {}, "required": []}}}}
        d3 = compute_tool_schemas_digest(schemas_c)
        self.assertNotEqual(d3, d1)

    def test_close_slot_mcp_gateway_deterministic(self) -> None:
        schemas = _make_schemas()
        cfg = _FakeCfg(persistent=True)
        ctx = {"mcp_on": True, "suppress_host_tools": False, "clean_cli_home": False, "mcp_config": cfg}
        env = _FakeEnvelope(schemas)
        srv, sess, spec, seq = build_or_reuse_turn_mcp_context(env, ctx, self.handle, self.registry)
        self.assertEqual(self.registry.active_count(), 1)
        self.registry.close_for_handle(self.handle)
        self.assertEqual(self.registry.active_count(), 0)
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "alpha", "arguments": {}}}
        with self.assertRaises((URLError, OSError)):
            _post_json(srv.url, body, f"Bearer {spec.bearer_token}")
        self.registry.close_for_handle(self.handle)
        self.assertEqual(self.registry.active_count(), 0)

    def test_close_slot_mcp_gateway_default_registry(self) -> None:
        schemas = _make_schemas()
        cfg = _FakeCfg(persistent=True)
        ctx = {"mcp_on": True, "suppress_host_tools": False, "clean_cli_home": False, "mcp_config": cfg}
        env = _FakeEnvelope(schemas)
        default_handle = object()
        srv, sess, spec, seq = build_or_reuse_turn_mcp_context(env, ctx, default_handle, default_slot_mcp_registry())
        self.assertEqual(default_slot_mcp_registry().active_count(), 1)
        try:
            close_slot_mcp_gateway(default_handle)
            self.assertEqual(default_slot_mcp_registry().active_count(), 0)
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "alpha", "arguments": {}}}
            with self.assertRaises((URLError, OSError)):
                _post_json(srv.url, body, f"Bearer {spec.bearer_token}")
        finally:
            close_slot_mcp_gateway(default_handle)
        self.assertEqual(default_slot_mcp_registry().active_count(), 0)

    def test_build_or_reuse_ephemeral_when_flag_off(self) -> None:
        schemas = _make_schemas()
        cfg = _FakeCfg(persistent=False)
        ctx = {"mcp_on": True, "suppress_host_tools": False, "clean_cli_home": False, "mcp_config": cfg}
        env = _FakeEnvelope(schemas)
        srv, sess, spec, seq = build_or_reuse_turn_mcp_context(env, ctx, self.handle, self.registry)
        self.assertIsNotNone(srv)
        self.assertIsNotNone(sess)
        self.assertIsNotNone(spec)
        self.assertFalse(spec.persistent_gateway)
        self.assertIsNone(seq)
        srv.close()

    def test_build_or_reuse_zero_canon_forces_ephemeral(self) -> None:
        schemas = _make_schemas()
        cfg = _FakeCfg(persistent=True)
        ctx = {"mcp_on": True, "suppress_host_tools": False, "clean_cli_home": False, "mcp_config": cfg, "is_zero_canon": True}
        env = _FakeEnvelope(schemas, is_zero_canon=True, review_profile="zero-strict")
        srv, sess, spec, seq = build_or_reuse_turn_mcp_context(env, ctx, self.handle, self.registry)
        self.assertIsNotNone(srv)
        self.assertIsNotNone(sess)
        self.assertIsNotNone(spec)
        self.assertFalse(spec.persistent_gateway)
        self.assertIsNone(seq)
        srv.close()

    def test_is_zero_canon_envelope(self) -> None:
        self.assertTrue(is_zero_canon_envelope(_FakeEnvelope({}, is_zero_canon=True)))
        self.assertTrue(is_zero_canon_envelope(_FakeEnvelope({}, review_profile="Zero-Canon")))
        self.assertFalse(is_zero_canon_envelope(_FakeEnvelope({}, review_profile="standard")))

    def test_default_registry_singleton(self) -> None:
        self.assertIs(default_slot_mcp_registry(), default_slot_mcp_registry())


if __name__ == "__main__":
    unittest.main()
