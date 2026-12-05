"""Unit coverage for the Qoder ACP provider; no CLI or network required."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import jsonschema
import pytest
import yaml

from adapters import ADAPTER_KINDS
from adapters.stdio_drivers import QoderAcpDriver
from adapters.stdio_resident_adapter import _PROTOCOLS
from core.provider_manifest import load_schema, validate_manifest
from core.session_plane.capabilities import DEFAULT_CAPABILITIES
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
    assert json.loads(chunk.reply_bytes) == {
        "jsonrpc": "2.0", "id": 42, "result": {"outcome": {"outcome": "cancelled"}},
    }


def test_manifest_and_capabilities():
    path = ROOT / "providers.d" / "qoder-acp.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    schema = load_schema(path.parent / "_schema" / "provider-manifest.schema.json")
    jsonschema.Draft202012Validator(schema).validate(doc)
    result = validate_manifest(doc, ADAPTER_KINDS, filename=path.name)
    assert result.ok, result.errors
    assert doc["discovery"]["static"] == ["qwen4-max", "minimax-m4", "step-5"]
    assert doc["family_rule"]["exact_map"]["step-5"] == "StepFun"
    assert doc["models_overrides"]["step-5"] == {
        "name": "Step 5 (Qoder ACP)",
        "efforts": ["off", "low", "medium", "high", "max"],
        "default_effort": "high",
        "context_window": 256000,
        "max_tokens": 65536,
        "input": ["text"],
    }
    caps = DEFAULT_CAPABILITIES["qoder-acp"]
    assert (caps.vendor_id, caps.protocol, caps.transport_class) == ("qoder", "qoder-acp", "stdio_resident")
    assert caps.supports_warm_zero_canon and caps.supports_logical_context_reset
    assert caps.max_slots == 1
