"""Contract tests execute supplied legacy method bodies with controlled dependencies."""
from __future__ import annotations

import __future__
import ast
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from core import bridge_response_seam as seam
from core.agy_auth_metadata import (
    AGY_SLOT_HEADER,
    capture_agy_slot_header,
    is_safe_agy_slot_id,
)
from core.telemetry_hooks import TelemetryHooksMixin

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "bridges/agy-bridge"


@pytest.fixture(autouse=True)
def reset_turn_headers():
    seam.clear_turn_response_headers()
    seam.clear_turn_peer_loopback()
    yield
    seam.clear_turn_response_headers()
    seam.clear_turn_peer_loopback()


def load_method(path: Path, owner: str, name: str, namespace: dict[str, Any]) -> Any:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == owner)
    method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == name)
    method.decorator_list = []
    module = ast.Module(body=[method], type_ignores=[])
    exec(compile(module, str(path), "exec", flags=__future_annotations()), namespace)
    return namespace[name]


def __future_annotations() -> int:
    return __future__.annotations.compiler_flag


def slot_helpers() -> Any:
    path = BRIDGE / "agy_runtime/docker_slot_runtime.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
             and node.name == "slot_response_headers"]
    namespace: dict[str, Any] = {
        "AGY_SLOT_HEADER": AGY_SLOT_HEADER, "is_safe_agy_slot_id": is_safe_agy_slot_id,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec",
                 flags=__future_annotations()), namespace)
    return namespace["slot_response_headers"]


@pytest.mark.parametrize("slot", ["duykhanhtran", " slot-2 ", "a._-", "a" * 64])
@pytest.mark.parametrize("loopback", [True, False])
def test_slot_header_visibility(slot, loopback):
    response = slot_helpers()
    expected = {"X-Agy-Slot-Id": slot.strip()} if loopback else {}
    assert response(slot, peer_is_loopback=loopback) == expected


@pytest.mark.parametrize("slot", ["off", "OFF", "", None, "user@example.com", "../secret", "a" * 65, "a\nb"])
def test_slot_header_rejects_disabled_or_unsafe_values(slot):
    response = slot_helpers()
    assert response(slot, peer_is_loopback=True) == {}


@pytest.mark.parametrize(("loopback", "slot", "pending", "expected"), [
    (True, "duykhanhtran", "pending", "duykhanhtran"),
    (False, "duykhanhtran", "pending", None),
    (True, "off", None, None),
    (True, "off", "pending", None),
    (True, None, "pending", "pending"),
    (False, None, "pending", None),
])
@pytest.mark.parametrize("explicit_key", [None, "X-Agy-Slot-Id", "x-agy-slot-id"])
def test_sse_start_slot_header(loopback, slot, pending, expected, explicit_key):
    seam.set_turn_response_headers({"X-Agy-Slot-Id": pending} if pending else None)
    namespace = {"consume_turn_response_headers": seam.consume_turn_response_headers,
                 "re": re, "build_conv_headers": lambda *a, **kw: {},
                 "is_loopback_peer": lambda h: loopback,
                 "AGY_SLOT_HEADER": AGY_SLOT_HEADER, "is_safe_agy_slot_id": is_safe_agy_slot_id,
                 "_effort_cap": SimpleNamespace(response_headers=lambda *a: {}),
                 "sanitizer_headers": lambda *a: []}
    start = load_method(BRIDGE / "agy_runtime/sse_stream_helpers.py", "SseStreamSession", "start", namespace)
    sent: dict[str, str] = {}
    handler = SimpleNamespace(client_address=("127.0.0.1", 1), send_response=Mock(),
                              send_header=lambda k, v: sent.update({k: v}), end_headers=Mock(),
                              _emit=lambda value: True)
    session = SimpleNamespace(handler=handler, ctx={"docker_slot": slot}, tool_turn=None,
                              chunk=lambda value: "chunk", bytes_emitted=0,
                              delivery=SimpleNamespace(mark_keepalive=Mock()))
    start(session, 200, [(explicit_key, "explicit")] if explicit_key else [])
    slots = [v for k, v in sent.items() if k.lower() == "x-agy-slot-id"]
    assert slots == (["explicit"] if explicit_key else [expected] if expected else [])
    assert seam.consume_turn_response_headers() == {}
    assert seam.finalize(200, {})[1] == {}


def resolve_runtime(kind):
    path = BRIDGE / "agy_runtime/docker_slot_runtime.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {"TurnRuntimeContext", "resolve_turn_runtime"}
    nodes = [node for node in tree.body
             if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names]
    kinds = SimpleNamespace(DOCKER=object(), HOST=object(), DENY=object())
    decision = SimpleNamespace(
        kind=getattr(kinds, kind, kinds.HOST), reason=SimpleNamespace(value="test"),
        identity=SimpleNamespace(slot="duykhanhtran", slot_sig="sig", digest="digest"),
        effective_cwd=Path("/work"), conv_dir=None, brain_dir=None,
        runtime_state_plan=None)
    from dataclasses import dataclass

    def _docker_turn_context(_sandbox_dir, context, _layout):
        slot = is_safe_agy_slot_id(context.docker_slot)
        if slot is not None:
            seam.set_turn_response_headers({AGY_SLOT_HEADER: slot})
        return context

    namespace = {
        "dataclass": dataclass, "Path": Path, "DecisionKind": kinds,
        "is_docker_launcher": lambda *a: kind != "NON_DOCKER",
        "load_docker_config": lambda *a: SimpleNamespace(sandbox_dir=Path("/sandbox")),
        "evaluate_policy": lambda *a: decision, "_host_dirs": lambda *a: (None, None),
        "AGY_SLOT_HEADER": AGY_SLOT_HEADER,
        "is_safe_agy_slot_id": is_safe_agy_slot_id,
        "set_turn_response_headers": seam.set_turn_response_headers,
        "clear_turn_response_headers": seam.clear_turn_response_headers,
        "_docker_turn_context": lambda _sandbox_dir, context, _layout: _docker_turn_context(_sandbox_dir, context, _layout),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec",
                 flags=__future_annotations()), namespace)
    req = SimpleNamespace(launcher_path="launcher", work_dir="/work", argv=(), req_id="req")
    return namespace["resolve_turn_runtime"](req)


@pytest.mark.parametrize("kind", ["DOCKER", "HOST", "DENY", "NON_DOCKER"])
@pytest.mark.parametrize("status", [200, 503])
@pytest.mark.parametrize("explicit_key", [None, "X-Agy-Slot-Id", "x-agy-slot-id"])
@pytest.mark.parametrize("peer_is_loopback", [True, False, None])
def test_json_slot_headers(kind, status, explicit_key, peer_is_loopback, monkeypatch):
    monkeypatch.setattr(seam, "resolved_mode", lambda flag: "off")
    seam.set_turn_response_headers({"X-Agy-Slot-Id": "stale"})
    from typing import Any, cast

    context = cast(Any, resolve_runtime(kind))
    assert context.decision_kind == ("host" if kind == "NON_DOCKER" else kind.lower())
    base = {"Retry-After": "3"}
    if explicit_key:
        base[explicit_key] = "explicit"
    original = dict(base)
    payload = {"choices": []} if status == 200 else {"error": "unavailable"}
    kwargs = {} if peer_is_loopback is None else {"peer_is_loopback": peer_is_loopback}
    result, headers = seam.finalize(status, payload, base, **kwargs)
    assert result is payload
    assert base == original
    assert headers["Retry-After"] == "3"
    slots = [v for k, v in headers.items() if k.lower() == "x-agy-slot-id"]
    assert slots == (["explicit"] if explicit_key else
                     ["duykhanhtran"] if kind == "DOCKER" and peer_is_loopback is True else [])
    assert seam.finalize(200, {})[1] == {}


@pytest.fixture
def request_scope_module(monkeypatch):
    import importlib

    monkeypatch.syspath_prepend(str(BRIDGE))
    return importlib.import_module("agy_runtime.loss_receipt_context")


@pytest.mark.parametrize("peer", ["127.0.0.1", "203.0.113.1"])
def test_request_scope_decorator_uses_tcp_peer(peer, request_scope_module, monkeypatch):
    monkeypatch.setattr(seam, "resolved_mode", lambda flag: "off")

    class Handler:
        client_address = (peer, 50000)

        @request_scope_module.begin_request_scope()
        def do_POST(self):
            resolve_runtime("DOCKER")
            return seam.finalize(200, {})[1]

    expected = {AGY_SLOT_HEADER: "duykhanhtran"} if peer == "127.0.0.1" else {}
    assert Handler().do_POST() == expected
    assert seam.consume_turn_response_headers() == {}
    assert seam.consume_turn_peer_loopback() is False


@pytest.mark.parametrize("peer", ["127.0.0.1", "203.0.113.1"])
def test_request_scope_exception_clears_next_request(peer, request_scope_module, monkeypatch):
    monkeypatch.setattr(seam, "resolved_mode", lambda flag: "off")

    class Handler:
        client_address = (peer, 50000)

        @request_scope_module.begin_request_scope()
        def do_POST(self, fail=False):
            if fail:
                resolve_runtime("DOCKER")
                raise RuntimeError("before finalize")
            return seam.finalize(200, {})[1]

    handler = Handler()
    with pytest.raises(RuntimeError, match="before finalize"):
        handler.do_POST(fail=True)
    assert seam.consume_turn_response_headers() == {}
    assert seam.consume_turn_peer_loopback() is False
    assert handler.do_POST() == {}


def test_request_scope_context_manager_cleans_state(request_scope_module):
    collector = None
    with pytest.raises(RuntimeError, match="scope"):
        with request_scope_module.begin_request_scope() as collector:
            assert isinstance(collector, request_scope_module.LossReceiptCollector)
            seam.set_turn_response_headers({AGY_SLOT_HEADER: "pending"})
            seam.set_turn_peer_loopback(True)
            raise RuntimeError("scope")
    assert seam.consume_turn_response_headers() == {}
    assert seam.consume_turn_peer_loopback() is False
    with request_scope_module.begin_request_scope() as following:
        assert collector is not None
        assert following is not collector
        assert following.merged() is None


@pytest.mark.parametrize("explicit_peer", [True, False, None])
def test_finalize_consumes_peer_even_when_flags_off(explicit_peer, monkeypatch):
    monkeypatch.setattr(seam, "resolved_mode", lambda flag: "off")
    seam.set_turn_peer_loopback(True)
    seam.set_turn_response_headers({AGY_SLOT_HEADER: "pending"})
    _, headers = seam.finalize(200, {}, peer_is_loopback=explicit_peer)
    assert headers == ({} if explicit_peer is False else {AGY_SLOT_HEADER: "pending"})
    assert seam.consume_turn_peer_loopback() is False
    assert seam.finalize(200, {})[1] == {}


def test_turn_headers_copy_replace_and_clear():
    headers = {"X-Agy-Slot-Id": "original", "": "ignored", "Empty": ""}
    seam.set_turn_response_headers(headers)
    headers["X-Agy-Slot-Id"] = "mutated"
    assert seam.consume_turn_response_headers() == {"X-Agy-Slot-Id": "original"}
    assert seam.consume_turn_response_headers() == {}
    for empty in (None, {}):
        seam.set_turn_response_headers(headers)
        seam.set_turn_response_headers(empty)
        assert seam.consume_turn_response_headers() == {}
    seam.set_turn_response_headers(headers)
    seam.clear_turn_response_headers()
    assert seam.consume_turn_response_headers() == {}


class Hooks(TelemetryHooksMixin):
    command = "POST"
    path = "/v1/chat/completions"
    _req_started_mono = 0.0
    _telemetry_sink = SimpleNamespace(is_enabled=lambda: True, record_request=lambda ev: None)


def hub_start() -> Any:
    import server as hub

    return load_method(ROOT / "server.py", "_HandlerSink", "start", {
        "AttemptPhase": hub.AttemptPhase, "telemetry_note": hub.telemetry_note,
        "capture_agy_slot_header": capture_agy_slot_header, "_zc_http": hub._zc_http,
        "allow_hub_client_response_header": hub.allow_hub_client_response_header,
        "_LOOPBACK_PEERS": hub._LOOPBACK_PEERS, "ClientGone": hub.ClientGone,
    })


@pytest.mark.parametrize("status", [200, 503])
@pytest.mark.parametrize("peer", ["127.0.0.1", "203.0.113.1"])
@pytest.mark.parametrize("already_sent", [True, False])
def test_upstream_slot_reaches_telemetry_before_client_filter(status, peer, already_sent):
    start = hub_start()
    handler: Any = Hooks()
    handler.headers = {"X-Agy-Slot-Id": "spoofed"}
    handler.client_address = (peer, 12345)
    handler._headers_already_sent = already_sent
    handler._transport_attempt = None
    metadata: dict[str, Any] = {"backend_id": "agy"}
    handler._telemetry_meta = lambda **values: metadata.update(values)
    sent: dict[str, str] = {}
    handler.send_response = Mock()
    handler.send_header = lambda k, v: sent.update({k.lower(): v})
    handler.end_headers = Mock()
    sink = SimpleNamespace(_handler=handler, _DROP=set(), _extra_names=set(), _extra_headers=[],
                           _client_gone_flag=False)
    start(sink, status, [("X-Agy-Slot-Id", "duykhanhtran"), ("Content-Length", "0")])
    event = handler._telemetry_event(metadata, status)
    assert event["account_id"] == "agy-slot:duykhanhtran"
    assert event["plan"] == "agy"
    if peer != "127.0.0.1" or already_sent:
        assert "x-agy-slot-id" not in sent
    else:
        assert sent["x-agy-slot-id"] == "duykhanhtran"
