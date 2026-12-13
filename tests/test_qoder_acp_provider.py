"""Unit coverage for the Qoder ACP provider; no CLI or network required."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

try:
    import jsonschema
except ModuleNotFoundError:
    jsonschema = None  # type: ignore[assignment]

from adapters import ADAPTER_KINDS
from adapters.stdio_drivers import QoderAcpDriver
from adapters.stdio_drivers.opencode_driver import OpenCodeDecodedChunk
from adapters.stdio_resident_adapter import StdioResidentAdapter, _PROTOCOLS
from core.provider_manifest import load_schema, validate_manifest
from core.session_plane.capabilities import DEFAULT_CAPABILITIES
from core.stdio_resident.mcp_capture_server import TurnMcpSessionSpec, TurnWireSessionScope
from core.stdio_resident.rpc_drivers import create_protocol_driver

ROOT = Path(__file__).resolve().parents[1]


class RpcHandle:
    def __init__(self):
        self.sent = []

    def write(self, payload):
        self.sent.append(json.loads(payload))

    def read_line(self, timeout_s=None):
        request = self.sent[-1]
        result = {"sessionId": "session-1"} if request["method"] == "session/new" else {}
        return SimpleNamespace(line=json.dumps({
            "jsonrpc": "2.0", "id": request["id"], "result": result,
        }))


def test_factory():
    assert isinstance(create_protocol_driver("qoder-acp"), QoderAcpDriver)
    assert "qoder-acp" in _PROTOCOLS


def test_build_argv():
    driver = QoderAcpDriver()
    original = ["qodercli"]
    assert driver.build_argv(original, {}) == ["qodercli", "--acp"]
    assert original == ["qodercli"]
    assert driver.build_argv(["qodercli", "--acp"], {}) == ["qodercli", "--acp"]


@pytest.mark.parametrize("emulate,profile,base,suppressed", [
    (True, "", {}, True),
    (False, "tools-suppressed", {}, True),
    (False, "", {"suppress_builtin_tools": True}, True),
    (True, "", {"suppress_builtin_tools": False}, False),
    (False, "", {}, False),
])
def test_turn_options_suppress_builtin_tools(emulate, profile, base, suppressed):
    driver = QoderAcpDriver()
    original = dict(base)
    options = driver.build_turn_options(
        base, SimpleNamespace(emulate_tools=emulate, slot_profile=profile),
    )
    assert base == original
    assert options["emulate_tools"] is emulate
    argv = driver.build_argv(["qodercli"], options)
    assert driver.slot_profile_key(options) == ("tools-suppressed" if suppressed else "default")
    if suppressed:
        assert argv == ["qodercli", "--acp", "--tools", "", "--strict-mcp-config"]
        assert driver.build_argv(argv, options) == argv
        assert driver.build_zero_canon_argv(argv) == argv
    else:
        assert argv == ["qodercli", "--acp"]


@pytest.mark.parametrize("flags", [
    ["--tools", "Read", "--strict-mcp-config"],
    ["--tools=Read", "--tools", "Grep", "--strict-mcp-config"],
    ["--tools", "--strict-mcp-config"],
])
def test_emulated_argv_replaces_existing_tools_flags(flags):
    driver = QoderAcpDriver()
    original = ["qodercli", "--acp", *flags]
    assert driver.build_argv(original, {"emulate_tools": True}) == [
        "qodercli", "--acp", "--tools", "", "--strict-mcp-config",
    ]
    assert original == ["qodercli", "--acp", *flags]


def test_adapter_argv_uses_emulated_turn_options():
    adapter = StdioResidentAdapter(
        "qoder-acp", {"protocol": "qoder-acp", "cli_argv": ["qodercli"]},
    )
    envelope = SimpleNamespace(emulate_tools=True, slot_profile="")
    assert adapter._build_argv(envelope) == [
        "qodercli", "--acp", "--tools", "", "--strict-mcp-config",
    ]


def test_build_env(monkeypatch):
    source = {
        "PATH": "/usr/bin", "QODER_PERSONAL_ACCESS_TOKEN": "test-token",
        "OPENAI_API_KEY": "foreign-key", "AWS_SECRET_ACCESS_KEY": "foreign-secret",
        "UNRELATED_SECRET": "foreign-value",
    }
    driver = QoderAcpDriver()
    assert driver.build_env(source) == {
        "PATH": "/usr/bin", "QODER_PERSONAL_ACCESS_TOKEN": "test-token",
    }
    for key, value in source.items():
        monkeypatch.setenv(key, value)
    inherited = driver.build_env(None)
    assert inherited["QODER_PERSONAL_ACCESS_TOKEN"] == "test-token"
    assert not {"OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "UNRELATED_SECRET"} & inherited.keys()


def test_qwen_off_and_cancel():
    driver, handle = QoderAcpDriver(), RpcHandle()
    assert driver.prepare_turn(handle, cwd="/tmp", model="qwen4-max", effort="off")
    assert [frame["method"] for frame in handle.sent] == [
        "session/new", "session/set_model", "session/set_config_option",
    ]
    assert handle.sent[1]["params"] == {"sessionId": "session-1", "modelId": "qmodel_latest"}
    assert handle.sent[2]["params"] == {
        "sessionId": "session-1", "configId": "reasoning_effort", "value": "none",
    }
    assert json.loads(driver.build_cancel_payload()) == {
        "jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "session-1"},
    }


def test_minimax_off_rejected_before_rpc(monkeypatch):
    driver, handle = QoderAcpDriver(), RpcHandle()
    rpc = Mock(side_effect=AssertionError("RPC must not be sent"))
    monkeypatch.setattr(driver, "_rpc", rpc)
    with pytest.raises(ValueError, match="^unsupported_reasoning_effort$"):
        driver.prepare_turn(handle, cwd="/tmp", model="minimax-m4", effort="off")
    rpc.assert_not_called()
    assert handle.sent == []


@pytest.mark.parametrize("model", ["step-5", "jmodel"])
@pytest.mark.parametrize("effort, expected", [("off", "none"), ("low", "low"), ("medium", "medium"), ("high", "high"), ("max", "max")])
def test_step_5_model_and_effort(model, effort, expected):
    assert QoderAcpDriver()._model_and_effort(model, effort) == ("jmodel", expected)


@pytest.mark.parametrize("model", ["step-5", "jmodel"])
def test_step_5_rejects_xhigh_before_rpc(monkeypatch, model):
    driver, handle = QoderAcpDriver(), RpcHandle()
    rpc = Mock(side_effect=AssertionError("RPC must not be sent"))
    monkeypatch.setattr(driver, "_rpc", rpc)
    with pytest.raises(ValueError, match="^unsupported_reasoning_effort$"):
        driver.prepare_turn(handle, cwd="/tmp", model=model, effort="xhigh")
    rpc.assert_not_called()
    assert handle.sent == []


def test_permission_default_deny():
    chunk = QoderAcpDriver().decode_line(json.dumps({
        "jsonrpc": "2.0", "id": 42, "method": "session/request_permission",
        "params": {"options": [{"optionId": "allow", "kind": "allow_always"}]},
    }))
    assert isinstance(chunk, OpenCodeDecodedChunk) and chunk.reply_bytes is not None
    assert json.loads(chunk.reply_bytes) == {
        "jsonrpc": "2.0", "id": 42, "result": {"outcome": {"outcome": "cancelled"}},
    }


def test_manifest_and_capabilities():
    path = ROOT / "providers.d" / "qoder-acp.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    schema = load_schema(path.parent / "_schema" / "provider-manifest.schema.json")
    if jsonschema is not None:
        jsonschema.Draft202012Validator(schema).validate(doc)
    result = validate_manifest(doc, ADAPTER_KINDS, filename=path.name)
    assert result.ok, result.errors
    assert doc["discovery"]["static"] == ["qwen4-max", "minimax-m4", "step-5"]
    assert doc["family_rule"]["exact_map"]["step-5"] == "StepFun"
    assert doc["models_overrides"]["step-5"] == {
        "name": "Step 5 (Qoder ACP)",
        "route_weight": 0,
        "efforts": ["off", "low", "medium", "high", "max"],
        "default_effort": "high",
        "context_window": 1048576,
        "max_tokens": 65536,
        "input": ["text"],
    }
    caps = DEFAULT_CAPABILITIES["qoder-acp"]
    assert (caps.vendor_id, caps.protocol, caps.transport_class) == ("qoder", "qoder-acp", "stdio_resident")
    assert caps.supports_warm_zero_canon and caps.supports_logical_context_reset
    assert caps.max_slots == 20
    assert doc["models_overrides"]["qwen4-max"]["route_weight"] == 0
    assert "quorum_eligible" not in doc["models_overrides"]["minimax-m4"]


def test_retired_qoder_is_disabled_and_absent_from_active_fleet():
    manifest = yaml.safe_load((ROOT / "providers.d/qoder-acp.yaml").read_text())
    assert manifest["enabled"] is False
    fleet = json.loads((ROOT / "fleet.json").read_text())
    assert fleet["backends"]["qoder-acp"]["enabled"] is False
    for model in fleet["models"]:
        assert model["backend"] != "qoder-acp"
        assert all(route["backend"] != "qoder-acp" for route in model.get("routing", {}).get("routes", []))
    assert {"minimax-m4", "step-5", "qwen4-max"} <= {m["id"] for m in fleet["models"]}
    assert all(alias["backend"] != "qoder-acp" for alias in fleet["aliases"].values())
    sidecar = json.loads((ROOT / "catalog.lock.json").read_text())
    assert sidecar["providers"]["qoder-acp"]["enabled"] is False


def test_retired_qoder_is_not_in_active_health_registry():
    import server

    assert server.BACKENDS.get("qoder-acp") is None
    assert all(adapter.id != "qoder-acp" for adapter in server.BACKENDS.adapters())


def test_retired_qoder_aliases_remain_parseable_without_active_routes():
    from core import model_blocks_ssot as blocks

    for alias in ("qoder", "qoder-acp", "qodercli"):
        assert blocks.normalize_transport(alias) == "qoder-acp"
        notes = f"## 2. Постоянные запреты\n| Qoder | `{alias}` | RETIRED | выведен |\n"
        assert blocks.section2_denied_sets(notes)[2] == frozenset({"qoder-acp"})
    for alias in ("minimax-plan", ":10830/minimax-plan/v1", ":10830/minimax-plan"):
        assert blocks.normalize_transport(alias) == "minimax-plan"
    assert blocks.cli_transports("minimax-m4") == ("minimax-plan",)
    assert blocks.cli_transports("step-5") == ("stepfun-plan", "opencode-go")
    assert "qoder-acp" not in blocks.cli_transports("qwen4-max")


import json  # noqa: E402,F811
import os  # noqa: E402,F811
import stat  # noqa: E402,F811
import threading  # noqa: E402,F811
from types import SimpleNamespace  # noqa: E402,F811

_CTX = {"cwd": "/tmp/qoder-a", "model": "qwen4-max", "effort": "high"}


class _ScriptedHandle:
    """Minimal ACP peer: answers each RPC with an empty result (session/new gets an id)."""

    def __init__(self, generation: int = 1) -> None:
        self.pid = 4242
        self.generation = generation
        self.sent: list[dict] = []
        self._out: list[str] = []

    def methods(self) -> list[str]:
        return [f["method"] for f in self.sent]

    def write(self, payload: bytes) -> None:
        frame = json.loads(payload)
        self.sent.append(frame)
        result: dict = {}
        if frame["method"] == "session/new":
            result["sessionId"] = f"s{self.methods().count('session/new')}"
        self._out.append(json.dumps({"jsonrpc": "2.0", "id": frame["id"], "result": result}))

    def read_line(self, timeout_s=None):
        return SimpleNamespace(line=self._out.pop(0)) if self._out else None


def _qoder_driver():
    from adapters.stdio_drivers.qoder_driver import QoderAcpDriver

    return QoderAcpDriver()


def _iso_env(tmp_path, **extra):
    return {"HOME": str(tmp_path), "BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "none.json"), **extra}


def _result_frame(result):
    return json.dumps({"jsonrpc": "2.0", "id": 9, "result": {"stopReason": "end_turn", **result}})


def test_agent_thought_chunk_text_is_reasoning():
    from adapters.stdio_drivers.opencode_driver import OpenCodeAcpDriver

    update = {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "step 1"}}
    line = json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s1", "update": update}})
    for drv in (_qoder_driver(), OpenCodeAcpDriver()):
        assert drv.decode_line(line).reasoning == "step 1"


def test_qoder_session_reused_across_threads():
    drv, handle = _qoder_driver(), _ScriptedHandle(generation=1)
    results: list[bool] = []
    worker = threading.Thread(target=lambda: results.append(drv.prepare_turn(handle, _CTX)))
    worker.start()
    worker.join()
    assert drv.prepare_turn(handle, _CTX) is True
    assert results == [True]
    assert handle.methods().count("session/new") == 1
    assert drv.active_session_id == "s1"
    assert handle.sent[0]["params"]["mcpServers"] == []
    assert json.loads(drv.encode_turn("hi", _CTX))["params"]["sessionId"] == "s1"


def test_capture_session_is_ephemeral_and_registers_cancel():
    drv, handle = _qoder_driver(), _ScriptedHandle(generation=1)
    assert drv.prepare_turn(handle, _CTX)
    spec = TurnMcpSessionSpec(
        mcp_url="http://127.0.0.1:12345/mcp", bearer_token="test-capture-token", server_name="bridge",
    )
    for session_id in ("s2", "s3"):
        with TurnWireSessionScope.bind(spec) as scope:
            assert drv.prepare_turn(handle, _CTX)
            assert drv.active_session_id == session_id
            assert drv._get_session(handle) is None
            new_frame = [frame for frame in handle.sent if frame["method"] == "session/new"][-1]
            assert new_frame["params"] == {"cwd": _CTX["cwd"], "mcpServers": [{
                "name": "bridge", "type": "http", "url": spec.mcp_url,
                "headers": [{"name": "Authorization", "value": "Bearer test-capture-token"}],
            }]}
            assert json.loads(scope.build_cancel_payload({})) == {
                "jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id},
            }
    assert drv.prepare_turn(handle, _CTX)
    assert drv.active_session_id == "s4"
    assert handle.sent[-3]["params"]["mcpServers"] == []
    assert drv.prepare_turn(handle, _CTX)
    assert handle.methods().count("session/new") == 4


@pytest.mark.parametrize("missing", ["mcp_url", "bearer_token", "server_name"])
def test_incomplete_capture_scope_preserves_session_reuse(missing):
    drv, handle = _qoder_driver(), _ScriptedHandle(generation=1)
    fields = {"mcp_url": "http://127.0.0.1:12345/mcp", "bearer_token": "test-token", "server_name": "bridge"}
    fields[missing] = ""
    with TurnWireSessionScope.bind(TurnMcpSessionSpec(**fields)) as scope:
        assert drv.prepare_turn(handle, _CTX)
        assert drv.prepare_turn(handle, _CTX)
        assert handle.methods().count("session/new") == 1
        assert handle.sent[0]["params"]["mcpServers"] == []
        assert scope.build_cancel_payload({}) is None


@pytest.mark.parametrize("tool_call, options, allowed", [
    ({"_meta": {"qoder": {"toolName": "mcp_call"}}, "rawInput": {"toolName": "mcp__bridge__read_file", "arguments": {"path": "a.py"}}}, [{"optionId": "proceed_once"}], True),
    ({"_meta": {"qoder": {"toolName": "mcp_call"}}, "rawInput": {"toolName": "mcp__bridge__Bash"}}, [{"optionId": "proceed_once"}], False),
    ({"_meta": {"qoder": {"toolName": "mcp_call"}}, "rawInput": {"toolName": "mcp__other__read_file"}}, [{"optionId": "proceed_once"}], False),
    ({"_meta": {"qoder": {"toolName": "mcp_call"}}}, [{"optionId": "proceed_once"}], False),
    ({"_meta": {"qoder": {"toolName": "mcp_call"}}, "rawInput": "mcp__bridge__read_file"}, [{"optionId": "proceed_once"}], False),
    ({"_meta": {"qoder": {"toolName": "Bash"}}, "rawInput": {"toolName": "mcp__bridge__read_file"}}, [{"optionId": "proceed_once"}], False),
    ({"_meta": {"qoder": {"toolName": "mcp__bridge__read_file"}}}, [{"optionId": "proceed_once"}], True),
    ({"_meta": {"qoder": {"toolName": "mcp__bridge__read_file"}}}, [{"optionId": "proceed_once", "kind": "allow_once"}], True),
    ({"_meta": {"toolName": "mcp__bridge__read_file"}}, [{"optionId": "proceed_once"}], False),
    ({"title": "mcp__bridge__read_file"}, [{"optionId": "proceed_once"}], False),
    ({"_meta": {"qoder": {"toolName": "Bash"}, "extra": {"toolName": "mcp__bridge__read_file"}}}, [{"optionId": "proceed_once"}], False),
    ({"_meta": {"qoder": {"toolName": "mcp__bridge__Bash"}}}, [{"optionId": "proceed_once"}], False),
    ({"_meta": {"qoder": {"toolName": "mcp__bridge__read_file"}}}, [{"optionId": "proceed_once", "kind": "allow_always"}], False),
    ({"title": "Bash"}, [{"optionId": "proceed_once"}], False),
    ({"title": "Read"}, [{"optionId": "proceed_once"}], False),
    ({"title": "mcp__other__read_file"}, [{"optionId": "proceed_once"}], False),
    ({"title": "mcp__bridge__"}, [{"optionId": "proceed_once"}], False),
    ({"title": "prefix_mcp__bridge__read_file"}, [{"optionId": "proceed_once"}], False),
    ({"title": "mcp__bridge__read_file"}, [{"optionId": "allow_always"}], False),
    ({"title": "mcp__bridge__read_file"}, None, False),
    ({"title": {"toolName": "mcp__bridge__read_file"}}, [{"optionId": "proceed_once"}], False),
    ({"title": "mcp__bridge__read_file"}, [None, "proceed_once"], False),
    ({"_meta": {"qoder": {"toolName": "Bash"}}, "title": "mcp__bridge__read_file"}, [{"optionId": "proceed_once"}], False),
])
def test_capture_permission_is_scoped(tool_call, options, allowed):
    drv = _qoder_driver()
    frame = json.dumps({
        "jsonrpc": "2.0", "id": 42, "method": "session/request_permission",
        "params": {"sessionId": "s1", "toolCall": tool_call, "options": options},
    })
    spec = TurnMcpSessionSpec(
        mcp_url="http://127.0.0.1:12345/mcp", bearer_token="test-token",
        allowed_tool_names=frozenset({"read_file"}),
    )
    with TurnWireSessionScope.bind(spec):
        assert drv.prepare_turn(_ScriptedHandle(), _CTX)
        chunk = drv.decode_line(frame)
        assert isinstance(chunk, OpenCodeDecodedChunk) and chunk.reply_bytes is not None
        outcome = {"outcome": "selected", "optionId": "proceed_once"} if allowed else {"outcome": "cancelled"}
        assert json.loads(chunk.reply_bytes) == {"jsonrpc": "2.0", "id": 42, "result": {"outcome": outcome}}
    chunk = drv.decode_line(frame)
    assert isinstance(chunk, OpenCodeDecodedChunk) and chunk.reply_bytes is not None
    assert json.loads(chunk.reply_bytes)["result"]["outcome"] == {"outcome": "cancelled"}


@pytest.mark.parametrize("session_params", [{}, {"sessionId": None}, {"sessionId": "foreign"}])
def test_capture_permission_rejects_missing_or_foreign_session(session_params):
    drv = _qoder_driver()
    spec = TurnMcpSessionSpec(
        mcp_url="http://127.0.0.1:12345/mcp", bearer_token="test-token",
        allowed_tool_names=frozenset({"read_file"}),
    )
    with TurnWireSessionScope.bind(spec):
        assert drv.prepare_turn(_ScriptedHandle(), _CTX)
        chunk = drv.decode_line(json.dumps({
            "jsonrpc": "2.0", "id": 42, "method": "session/request_permission",
            "params": {**session_params, "toolCall": {"_meta": {"qoder": {"toolName": "mcp__bridge__read_file"}}},
                       "options": [{"optionId": "proceed_once"}]},
        }))
        assert isinstance(chunk, OpenCodeDecodedChunk)
        assert json.loads(chunk.reply_bytes)["result"]["outcome"] == {"outcome": "cancelled"}


def test_capture_permission_rejects_empty_allowlist():
    drv = _qoder_driver()
    spec = TurnMcpSessionSpec(mcp_url="http://127.0.0.1:12345/mcp", bearer_token="test-token")
    with TurnWireSessionScope.bind(spec):
        assert drv.prepare_turn(_ScriptedHandle(), _CTX)
        chunk = drv.decode_line(json.dumps({
            "jsonrpc": "2.0", "id": 42, "method": "session/request_permission",
            "params": {"sessionId": "s1", "toolCall": {"_meta": {"qoder": {"toolName": "mcp__bridge__read_file"}}},
                       "options": [{"optionId": "proceed_once"}]},
        }))
        assert isinstance(chunk, OpenCodeDecodedChunk)
        assert json.loads(chunk.reply_bytes)["result"]["outcome"] == {"outcome": "cancelled"}


@pytest.mark.parametrize("options, selected", [
    ([{"optionId": "other", "kind": "allow_once"}], "other"),
    ([{"optionId": "a", "kind": "allow_once"}, {"optionId": "b", "kind": "allow_once"}], None),
    ([{"optionId": "a", "kind": "allow_once"}, {"optionId": "proceed_once"}], "proceed_once"),
    ([{"optionId": "proceed_once", "kind": None}], None),
    ([{"kind": "allow_once"}], None),
    ([{"optionId": "", "kind": "allow_once"}], None),
])
def test_capture_permission_selects_only_unambiguous_once_option(options, selected):
    drv = _qoder_driver()
    spec = TurnMcpSessionSpec(
        mcp_url="http://127.0.0.1:12345/mcp", bearer_token="test-token",
        allowed_tool_names=frozenset({"read_file"}),
    )
    with TurnWireSessionScope.bind(spec):
        assert drv.prepare_turn(_ScriptedHandle(), _CTX)
        chunk = drv.decode_line(json.dumps({
            "jsonrpc": "2.0", "id": 42, "method": "session/request_permission",
            "params": {"sessionId": "s1", "toolCall": {"_meta": {"qoder": {"toolName": "mcp__bridge__read_file"}}},
                       "options": options},
        }))
        expected = {"outcome": "selected", "optionId": selected} if selected else {"outcome": "cancelled"}
        assert isinstance(chunk, OpenCodeDecodedChunk)
        assert json.loads(chunk.reply_bytes)["result"]["outcome"] == expected


@pytest.mark.parametrize("failure", ["session/new", "missing_session_id", "session/set_model", "session/set_config_option"])
def test_capture_setup_failure_leaves_no_authorization_or_cancel(monkeypatch, failure):
    drv, handle = _qoder_driver(), _ScriptedHandle()
    spec = TurnMcpSessionSpec(
        mcp_url="http://127.0.0.1:12345/mcp", bearer_token="test-token",
        allowed_tool_names=frozenset({"read_file"}),
    )
    with TurnWireSessionScope.bind(spec):
        assert drv.prepare_turn(handle, _CTX)
        assert drv.active_session_id == "s1"
    original_rpc = drv._rpc

    def failing_rpc(handle, method, params, timeout_s):
        assert drv._active_capture_session_id is None
        assert TurnWireSessionScope.current().build_cancel_payload({}) is None
        if failure == "missing_session_id" and method == "session/new":
            return {}
        return None if method == failure else original_rpc(handle, method, params, timeout_s)

    monkeypatch.setattr(drv, "_rpc", failing_rpc)
    with TurnWireSessionScope.bind(spec) as scope:
        assert drv.prepare_turn(handle, _CTX) is False
        assert scope.build_cancel_payload({}) is None
        assert drv._active_capture_session_id is None
        assert drv.active_session_id is None


def test_capture_cancel_builder_keeps_created_session_id():
    drv, handle = _qoder_driver(), _ScriptedHandle()
    spec = TurnMcpSessionSpec(mcp_url="http://127.0.0.1:12345/mcp", bearer_token="test-token")
    with TurnWireSessionScope.bind(spec) as scope:
        assert drv.prepare_turn(handle, _CTX)
        drv._acp._active_session_id = "foreign"
        assert json.loads(scope.build_cancel_payload({}))["params"] == {"sessionId": "s1"}


def test_runtime_capture_allowlist_comes_from_turn_schemas():
    from core.stdio_resident.runtime_wire import _build_turn_mcp_context

    schemas = {"read_file": {"name": "read_file", "parameters": {"type": "object"}}}
    envelope = SimpleNamespace(emulate_tools=True, tool_schemas=schemas, tool_choice=None)
    config = SimpleNamespace(mcp_tool_capture_enabled=True, suppress_builtin_tools_enabled=True)
    server, session, wire = _build_turn_mcp_context(envelope, {"mcp_config": config})
    try:
        assert server is not None and session is not None and wire is not None
        assert wire.allowed_tool_names == frozenset({"read_file"})
        assert wire.allowed_tool_names == frozenset(session.spec.tool_schemas)
    finally:
        if server is not None:
            server.close()


@pytest.mark.parametrize("missing", ["mcp_url", "bearer_token", "server_name"])
def test_incomplete_capture_scope_denies_permission(missing):
    fields = {"mcp_url": "http://127.0.0.1:12345/mcp", "bearer_token": "test-token", "server_name": "bridge"}
    fields[missing] = ""
    with TurnWireSessionScope.bind(TurnMcpSessionSpec(**fields)):
        chunk = _qoder_driver().decode_line(json.dumps({
            "jsonrpc": "2.0", "id": 42, "method": "session/request_permission",
            "params": {"toolCall": {"title": "mcp__bridge__read_file"}, "options": [{"optionId": "proceed_once"}]},
        }))
        assert isinstance(chunk, OpenCodeDecodedChunk) and chunk.reply_bytes is not None
        assert json.loads(chunk.reply_bytes)["result"]["outcome"] == {"outcome": "cancelled"}


def test_qoder_fresh_session_forced():
    cases = [
        ({"review_profile": "Zero-Canon"}, 1),
        ({"new_thread": True}, 1),
        ({}, 0),
        ({"model": "step-5"}, 1),
        ({"effort": "low"}, 1),
        ({"cwd": "/tmp/qoder-b"}, 1),
    ]
    for override, generation in cases:
        drv, handle = _qoder_driver(), _ScriptedHandle(generation=generation)
        assert drv.prepare_turn(handle, _CTX)
        assert drv.prepare_turn(handle, {**_CTX, **override})
        assert handle.methods().count("session/new") == 2, override


def test_zero_canon_argv_is_idempotent_and_pure():
    drv = _qoder_driver()
    argv = ["qodercli"]
    out = drv.build_zero_canon_argv(argv)
    assert argv == ["qodercli"]
    assert out == ["qodercli", "--acp", "--tools", "", "--strict-mcp-config"]
    assert drv.build_zero_canon_argv(out) == out


def test_zero_canon_argv_normalizes_caller_tools_flags():
    drv = _qoder_driver()
    expected = ["qodercli", "--acp", "--tools", "", "--strict-mcp-config"]
    inputs = [
        ["qodercli", "--tools", "read"],
        ["qodercli", "--tools=bash"],
        ["qodercli", "--tools", "read", "--strict-mcp-config", "--tools=write"],
    ]
    for argv in inputs:
        snapshot = list(argv)
        out = drv.build_zero_canon_argv(argv)
        assert argv == snapshot
        assert out == expected, argv
        assert out.count("--tools") == 1
        assert not any(item.startswith("--tools=") for item in out)
        assert out.count("--strict-mcp-config") == 1
        assert drv.build_zero_canon_argv(out) == out


def test_zero_canon_session_never_reused_by_standard_turn():
    zc_ctx = {**_CTX, "review_profile": "Zero-Canon"}
    drv, handle = _qoder_driver(), _ScriptedHandle(generation=1)
    assert drv.prepare_turn(handle, zc_ctx)
    assert drv._acp._active_session_id == "s1"
    assert drv._get_session(handle) is None
    assert drv.prepare_turn(handle, _CTX)
    assert handle.methods().count("session/new") == 2
    assert drv._acp._active_session_id == "s2"


def test_standard_zero_canon_standard_forces_three_new_sessions():
    zc_ctx = {**_CTX, "review_profile": "Zero-Canon"}
    drv, handle = _qoder_driver(), _ScriptedHandle(generation=1)
    assert drv.prepare_turn(handle, _CTX)
    assert drv._acp._active_session_id == "s1"
    assert drv.prepare_turn(handle, zc_ctx)
    assert drv._acp._active_session_id == "s2"
    assert drv._get_session(handle) is None
    assert drv.prepare_turn(handle, _CTX)
    assert drv._acp._active_session_id == "s3"
    assert handle.methods().count("session/new") == 3


def test_zero_canon_env_isolates_home_and_keeps_token(tmp_path):
    root = tmp_path / "slot"
    base = {"PATH": "/bin", "QODER_PERSONAL_ACCESS_TOKEN": "tok", "OPENAI_API_KEY": "leak"}
    env = _qoder_driver().build_zero_canon_env(base, str(root))
    r = str(root)
    assert env["HOME"] == r and env["QODER_CLI_HOME"] == r
    assert env["QODER_CONFIG_DIR"] == os.path.join(r, ".qoder")
    assert env["XDG_CONFIG_HOME"] == os.path.join(r, ".config")
    assert env["XDG_DATA_HOME"] == os.path.join(r, ".local", "share")
    assert env["XDG_CACHE_HOME"] == os.path.join(r, ".cache")
    assert env["XDG_STATE_HOME"] == os.path.join(r, ".local", "state")
    assert env["BRIDGE_ZERO_CANON"] == "1"
    assert env["QODER_PERSONAL_ACCESS_TOKEN"] == "tok"
    assert "OPENAI_API_KEY" not in env
    assert stat.S_IMODE((root / ".qoder").stat().st_mode) == 0o700


def test_zero_canon_env_rejects_symlinked_qoder_dir(tmp_path):
    import pytest

    root = tmp_path / "slot"
    root.mkdir()
    (root / ".qoder").symlink_to(tmp_path)
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        _qoder_driver().build_zero_canon_env({}, str(root))


def test_qoder_static_zero_canon_cwd(tmp_path):
    from core.zc_static_cwd_and_source import resolve_zero_canon_cwd

    static = tmp_path / "static-cwd"
    root = str(tmp_path / "root")
    env = _iso_env(tmp_path, BRIDGE_QODER_STATIC_ZC_CWD_PATH=str(static))
    cwd = resolve_zero_canon_cwd(_qoder_driver(), root, environ=env)
    assert os.path.realpath(cwd) == os.path.realpath(static)
    off = _iso_env(tmp_path, BRIDGE_QODER_STATIC_ZC_CWD_ENABLED="false")
    assert resolve_zero_canon_cwd(_qoder_driver(), root, environ=off) == os.path.join(root, "cwd")


def test_qoder_persisted_zero_canon_home(tmp_path, monkeypatch):
    import pytest
    from core.session_plane import zc_env_guard
    from core.zero_canon_persisted_home import build_persisted_zc_env

    slots_root = tmp_path / "zc-slots"
    slots_root.mkdir(mode=0o700)
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", frozenset())
    monkeypatch.setattr(zc_env_guard, "DEFAULT_ZC_SLOTS_ROOT", slots_root)

    drv, root = _qoder_driver(), slots_root / "zc-qoder-slot"
    root.mkdir(mode=0o700)
    base = {"PATH": "/bin", "QODER_PERSONAL_ACCESS_TOKEN": "tok"}
    # turn 1: home not yet initialized
    assert build_persisted_zc_env(drv, base, root) is None
    drv.build_zero_canon_env(base, str(root))
    # turn 2: clean persisted home yields env
    env = build_persisted_zc_env(drv, base, root)
    assert env is not None
    assert env["QODER_CONFIG_DIR"] == os.path.join(str(root), ".qoder")
    assert "QODER_CLI_HOME" in env
    assert env["BRIDGE_ZERO_CANON"] == "1"
    assert env["QODER_PERSONAL_ACCESS_TOKEN"] == "tok"
    # contamination is rejected
    (root / "AGENTS.md").write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        build_persisted_zc_env(drv, base, root)


def test_qoder_usage_reads_acp_extended_fields():
    usage_in = {
        "inputTokens": 100, "outputTokens": 20, "cachedReadTokens": 500,
        "cachedWriteTokens": 7, "thoughtTokens": 5,
    }
    usage = _qoder_driver().decode_line(_result_frame({"usage": usage_in})).usage
    assert usage is not None
    assert (usage.cache_read_tokens, usage.cache_creation_tokens, usage.reasoning_tokens) == (500, 7, 5)


def test_qoder_usage_falls_back_to_quota():
    drv = _qoder_driver()
    meta = {"quota": {"total_credits": 0.5, "token_count": {"input_tokens": 11, "output_tokens": 4}}}
    frame = _result_frame({"usage": {"inputTokens": 0, "outputTokens": 0}, "_meta": meta})
    chunk = drv.decode_line(frame)
    assert chunk.usage is not None and chunk.usage.input_tokens == 11
    assert chunk.total_credits == 0.5
    assert chunk.usage.total_credits == 0.5
    assert drv._last_quota["total_credits"] == 0.5


def test_qoder_credits_zero_tokens_and_session_delta():
    drv, handle = _qoder_driver(), _ScriptedHandle(generation=1)
    assert drv.prepare_turn(handle, _CTX)
    c1 = drv.decode_line(_result_frame({"usage": {"inputTokens": 0, "outputTokens": 0}, "_meta": {"quota": {"total_credits": 0.25}}}))
    assert c1.total_credits == 0.25
    assert c1.usage is not None and c1.usage.total_credits == 0.25
    # Reused ACP session reports cumulative quota; driver emits per-turn delta
    assert drv.prepare_turn(handle, _CTX)
    c2 = drv.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 0.40}}}))
    assert c2.usage is None
    assert c2.total_credits == pytest.approx(0.15)
    # New ACP session resets baseline
    assert drv.prepare_turn(handle, {**_CTX, "new_thread": True})
    c3 = drv.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 0.12}}}))
    assert c3.total_credits == pytest.approx(0.12)


def test_qoder_evict_session_retains_credit_baseline_and_active_retention():
    from adapters.stdio_drivers.qoder_driver import _MAX_CACHED_SESSIONS

    drv, handle = _qoder_driver(), _ScriptedHandle(generation=1)
    assert drv.prepare_turn(handle, _CTX)
    assert drv.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 1.0}}})).total_credits == pytest.approx(1.0)
    assert drv.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 2.5}}})).total_credits == pytest.approx(1.5)
    # _evict_session drops handle mapping but retains per-session credit baseline
    drv._evict_session(handle)
    assert drv.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 3.0}}})).total_credits == pytest.approx(0.5)

    # Interleaved sessions & active session retention across _MAX_CACHED_SESSIONS
    drv2 = _qoder_driver()
    h_active = _ScriptedHandle(generation=1)
    assert drv2.prepare_turn(h_active, _CTX)
    active_sid = drv2.active_session_id
    assert active_sid is not None
    assert drv2.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 2.0}}})).total_credits == pytest.approx(2.0)

    # Fill _session_credits beyond _MAX_CACHED_SESSIONS using inactive sessions
    for idx in range(_MAX_CACHED_SESSIONS + 5):
        h_other = _ScriptedHandle(generation=1)
        assert drv2.prepare_turn(h_other, _CTX)
        drv2._evict_session(h_other)
        drv2._acp._active_session_id = f"other-{idx}"
        assert drv2.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 0.1 * (idx + 1)}}})).total_credits == pytest.approx(0.1 * (idx + 1))

    # Re-activating h_active's session keeps its 2.0 baseline
    drv2._acp._active_session_id = active_sid
    assert drv2.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 2.7}}})).total_credits == pytest.approx(0.7)

    # Standalone calls without active_session_id still compute deltas under sentinel key
    drv_anon = _qoder_driver()
    assert drv_anon.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 1.0}}})).total_credits == pytest.approx(1.0)
    assert drv_anon.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 1.5}}})).total_credits == pytest.approx(0.5)


def test_qoder_protected_sids_preserve_anon_and_active_at_capacity():
    from adapters.stdio_drivers.qoder_driver import _ANON_SESSION_CREDITS_KEY, _MAX_CACHED_SESSIONS

    drv = _qoder_driver()
    handles: list[_ScriptedHandle] = []
    for idx in range(_MAX_CACHED_SESSIONS):
        h_named = _ScriptedHandle(generation=1)
        handles.append(h_named)
        assert drv.prepare_turn(h_named, _CTX)
        sid = f"named-{idx}"
        drv._sessions[drv._session_key(h_named)] = drv._sessions[drv._session_key(h_named)].__class__(
            session_id=sid, model_id="qmodel_latest", mapped_effort="high", eff_cwd="/tmp/qoder-a", is_zero_canon=False,
        )
        drv._acp._active_session_id = sid
        assert drv.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 0.5}}})).total_credits == pytest.approx(0.5)

    # 128 named active sessions + active_session_id=None -> __anon__ protected & deltas [1.0, 0.5, 0.0]
    drv._acp._active_session_id = None
    deltas = [
        drv.decode_line(_result_frame({"_meta": {"quota": {"total_credits": val}}})).total_credits
        for val in (1.0, 1.5, 1.5)
    ]
    assert deltas == [pytest.approx(1.0), pytest.approx(0.5), pytest.approx(0.0)]
    assert _ANON_SESSION_CREDITS_KEY in drv._session_credits
    assert len(drv._session_credits) <= _MAX_CACHED_SESSIONS + 1

    # 129th active named SID also protects old active baselines without evicting them
    drv._acp._active_session_id = "named-129"
    assert drv.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 0.8}}})).total_credits == pytest.approx(0.8)
    assert len(drv._session_credits) <= _MAX_CACHED_SESSIONS + 2
    drv._acp._active_session_id = "named-0"
    assert drv.decode_line(_result_frame({"_meta": {"quota": {"total_credits": 0.9}}})).total_credits == pytest.approx(0.4)


def test_retired_qoder_provider_scope_not_registered():
    import server

    assert "qoder-acp" not in server.PROVIDER_SCOPES


def test_persistent_mcp_gateway_reuses_acp_session_and_rebinds_cancel():
    spec = TurnMcpSessionSpec(mcp_url="http://example.local/mcp", bearer_token="tok", server_name="srv", allowed_tool_names=frozenset(["tool_a"]), tool_schemas_digest="d1", persistent_gateway=True)
    drv = _qoder_driver()
    handle = _ScriptedHandle(generation=1)
    with TurnWireSessionScope.bind(spec) as scope:
        assert drv.prepare_turn(handle, {**_CTX, "review_profile": "default"})
        sid1 = drv._acp._active_session_id
        assert sid1
        assert drv._active_capture_session_id == sid1
        assert drv._get_session(handle) is not None
        assert scope.build_cancel_payload({}) == drv._build_cancel_payload_for(sid1)
        # second warm turn on the same handle: session/new must NOT be called again
        assert drv.prepare_turn(handle, {**_CTX, "review_profile": "default"})
        sid2 = drv._acp._active_session_id
        assert sid2 == sid1
        assert drv._active_capture_session_id == sid1
        assert scope.build_cancel_payload({}) == drv._build_cancel_payload_for(sid1)
        assert drv._get_session(handle).session_id == sid1


def test_persistent_mcp_digest_change_triggers_new_session_and_full_prompt_fallback():
    spec_d1 = TurnMcpSessionSpec(mcp_url="http://example.local/mcp", bearer_token="tok", server_name="srv", allowed_tool_names=frozenset(["tool_a"]), tool_schemas_digest="d1", persistent_gateway=True)
    spec_d2 = TurnMcpSessionSpec(mcp_url="http://example.local/mcp", bearer_token="tok", server_name="srv", allowed_tool_names=frozenset(["tool_a"]), tool_schemas_digest="d2", persistent_gateway=True)
    drv = _qoder_driver()
    handle = _ScriptedHandle(generation=1)
    with TurnWireSessionScope.bind(spec_d1) as scope:
        assert drv.prepare_turn(handle, {**_CTX, "review_profile": "default"})
        sid1 = drv._acp._active_session_id
        assert drv._active_capture_session_id == sid1
        assert scope.build_cancel_payload({}) == drv._build_cancel_payload_for(sid1)
    with TurnWireSessionScope.bind(spec_d2) as scope:
        # digest changed -> fingerprint mismatch -> session/new called again
        assert drv.prepare_turn(handle, {**_CTX, "review_profile": "default"})
        sid2 = drv._acp._active_session_id
        assert sid2 != sid1
        assert drv._active_capture_session_id == sid2
        assert scope.build_cancel_payload({}) == drv._build_cancel_payload_for(sid2)
    # fresh warm-turn session must trigger the full-prompt fallback substitution
    encoded = drv.encode_turn("DELTA_ONLY", {**_CTX, "_full_prompt_fallback": "FULL_CONTEXT_PROMPT"})
    assert b"FULL_CONTEXT_PROMPT" in encoded
    assert b"DELTA_ONLY" not in encoded


def test_persistent_mcp_zero_canon_never_caches_or_reuses():
    spec = TurnMcpSessionSpec(mcp_url="http://example.local/mcp", bearer_token="tok", server_name="srv", allowed_tool_names=frozenset(["tool_a"]), tool_schemas_digest="d1", persistent_gateway=True)
    drv = _qoder_driver()
    handle = _ScriptedHandle(generation=1)
    with TurnWireSessionScope.bind(spec) as scope:
        assert drv.prepare_turn(handle, {**_CTX, "review_profile": "zero-canon"})
        sid1 = drv._acp._active_session_id
        assert sid1
        assert drv._get_session(handle) is None
        assert drv._active_capture_session_id is None
        assert scope.build_cancel_payload({}) is None
    with TurnWireSessionScope.bind(spec) as scope:
        # Zero-Canon is strictly isolated: no reuse, no cache, session/new again
        assert drv.prepare_turn(handle, {**_CTX, "review_profile": "zero-canon"})
        sid2 = drv._acp._active_session_id
        assert sid2 != sid1
        assert drv._get_session(handle) is None
        assert drv._active_capture_session_id is None
        assert scope.build_cancel_payload({}) is None
    # Zero-Canon never registers an MCP scope: cancel goes through the driver
    assert isinstance(drv.build_cancel_payload(), bytes)
