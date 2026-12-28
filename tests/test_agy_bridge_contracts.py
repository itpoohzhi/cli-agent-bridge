"""W07 · VER-001/005. Изолированные контракты политики, разбора и диагностики AGY."""

from __future__ import annotations

import ast
import itertools
import json
import logging
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest

from adapters import agy_live_bridge as live
from adapters.agy_config import AgyConfigResolver
from core import tool_emulation
from core.agy_flag_config import load_agy_turn_policy, select_agy_config_path
from core.agy_tool_guard_flags import AgyFlagSnapshotStore, AgyToolGuardFlags
from core.agy_turn_policy import AgyTurnPolicy, format_effective_policy_receipt
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES, MIN_FRAME_BYTES
from core.tool_envelope_reconstruct import reconstruct_tool_call

_AGY = "AGY_BRIDGE_DYNAMIC_CONFIG_PATH"
_HUB = "BRIDGE_DYNAMIC_CONFIG_PATH"
_FLAGS = (
    "BRIDGE_AGY_ENVELOPE_RECONSTRUCT_ENABLED",
    "AGY_RESIDENT_FRAME_CLAMP_ENABLED",
    "AGY_RESIDENT_CHUNKING_ENABLED",
    "AGY_POOL_CANONICAL_USAGE_ENABLED",
    "AGY_BRIDGE_DIAGNOSTICS_ENABLED",
)


def _values(policy: AgyTurnPolicy) -> tuple[bool, ...]:
    return (
        policy.envelope_reconstruct_enabled, policy.resident_frame_clamp_enabled,
        policy.resident_chunking_enabled, policy.pool_canonical_usage_enabled,
        policy.diagnostics_enabled,
    )


def test_flags_config_split_and_reload(tmp_path: Path) -> None:
    agy, hub = tmp_path / "agy.json", tmp_path / "hub.json"
    hub.write_text(json.dumps(dict.fromkeys(_FLAGS, True)))
    env = {_HUB: str(hub), "HOME": str(tmp_path)}
    assert select_agy_config_path(env, allow_legacy_hub=False) == (None, "none")
    assert _values(load_agy_turn_policy(env=env)) == (False,) * 5

    env.update(dict.fromkeys(_FLAGS, "true"))
    env[_AGY] = str(agy)
    agy.write_text(json.dumps(dict.fromkeys(_FLAGS, False)))
    assert select_agy_config_path(env, allow_legacy_hub=False) == (str(agy), "agy_dynamic_config")
    resolver = AgyConfigResolver(tmp_path, env)
    first = live.load_live_turn_policy(env=env, generation=resolver.snapshot().revision)
    assert not first.corrupt and _values(first) == (False,) * 5

    agy.write_text(json.dumps(dict.fromkeys(_FLAGS, True)))
    assert resolver.reload().ok
    second = live.load_live_turn_policy(env=env, generation=resolver.snapshot().revision)
    assert second.generation == first.generation + 1 and _values(second) == (True,) * 5
    agy.write_text("{")
    broken = live.load_live_turn_policy(env=env, generation=second.generation)
    assert broken.corrupt and _values(broken) == (False,) * 5
    assert _values(first) == (False,) * 5 and _values(second) == (True,) * 5


@pytest.mark.parametrize("bits", tuple(itertools.product([False, True], repeat=5)))
def test_matrix_32_combinations(tmp_path: Path, bits: tuple[bool, ...]) -> None:
    path = tmp_path / "agy.json"
    snapshot = dict(zip(_FLAGS, bits, strict=True))
    path.write_text(json.dumps(snapshot))
    env = {key: str(not value) for key, value in snapshot.items()}
    policy = load_agy_turn_policy(env={_AGY: str(path), **env})
    assert not policy.corrupt and _values(policy) == bits
    assert all(dict(policy.sources)[key] == "agy_dynamic_config" for key in _FLAGS)
    receipt = format_effective_policy_receipt(policy)
    assert all(receipt[key] is bit for key, bit in zip("ELCUD", bits, strict=True))


@pytest.mark.parametrize("value", [True, False, 65536.0, 65536.5, MIN_FRAME_BYTES - 1,
                                   HARD_FRAME_CLAMP_BYTES + 1, "64 KiB"])
def test_flags_invalid_frame_policy(tmp_path: Path, value: object) -> None:
    path = tmp_path / "agy.json"
    path.write_text(json.dumps({_FLAGS[1]: True, "frame_clamp_bytes": value}))
    policy = load_agy_turn_policy(env={_AGY: str(path), "AGY_RESIDENT_FRAME_CLAMP_BYTES": "65536"})
    assert policy.resident_frame_clamp_enabled and not policy.corrupt
    assert policy.frame_policy_valid is False and policy.frame_policy_reason == "invalid_frame_policy"
    assert policy.frame_clamp_bytes is None


def test_flags_receipt_allowlist(caplog: pytest.LogCaptureFixture) -> None:
    secret = "/private/secret.env"
    sources = (("ENV_TOKEN", secret),)
    policy = AgyTurnPolicy(generation=7, diagnostics_enabled=True, sources=sources,
                           resident_frame_clamp_enabled=True, frame_clamp_bytes=65536)
    flags = Mock(spec=AgyToolGuardFlags, selected_path=secret, sources=sources, repair_enabled=True,
                 cap_cutoff_enabled=secret, post_call_cutoff_enabled=1)
    dirty = cast(dict[str, bool | int], {
        "max_calls": True, "cap_cutoff_enabled": secret, "post_call_cutoff_enabled": 1,
        "tool_json_repair_enabled": True, "ENV_TOKEN": secret, "unknown": 42,
    })
    expected = {
        "event": "reload", "generation": 7, "E": False, "L": True, "C": False, "U": False,
        "D": True, "frame_clamp_bytes": 65536, "frame_policy_valid": True,
        "frame_policy_reason": None, "corrupt": False, "tool_json_repair_enabled": True,
    }
    receipt = format_effective_policy_receipt(policy, event="reload", turn_flags=dirty)
    assert receipt == expected
    assert format_effective_policy_receipt(policy, turn_flags={"max_calls": 5})["max_calls"] == 5
    caplog.set_level(logging.INFO, logger=live.__name__)
    assert live.log_effective_policy_if_enabled(AgyTurnPolicy(), flags=flags) is None
    assert not caplog.records
    logged = live.log_effective_policy_if_enabled(policy, event="reload", flags=flags)
    assert logged == expected
    (record,) = caplog.records
    assert vars(record)["receipt"] == expected
    for key, value in expected.items():
        assert type(receipt[key]) is type(logged[key]) is type(value)
    assert secret not in caplog.text and "ENV_TOKEN" not in caplog.text


_FRACTURED = '{"path": "/tmp/a"}, "id": "call-1", "name": "read_demo"}'
_WRONG_CLOSE = (
    '{"arguments":{"path":"a"},"id":"1","name":"read_demo"}</tool> '
    '<tool_call>{"arguments":{"path":"b"},"id":"2","name":"read_demo"}'
)


def _schemas() -> dict[str, object]:
    return {"read_demo": {"type": "object", "properties": {"path": {"type": "string"}},
                          "required": ["path"], "additionalProperties": False}}


def test_envelope_fractured() -> None:
    result = reconstruct_tool_call(_FRACTURED, _schemas(), enabled=True,
                                   json_repair_enabled=True, v2_enabled=False)
    expected = {"name": "read_demo", "arguments": {"path": "/tmp/a"}}
    assert result.outcome == "accept" and result.call == {"id": "call-1", **expected}
    assert tool_emulation._parse_tool_call_block(
        _FRACTURED, _schemas(), envelope_reconstruct_enabled=True,
        json_repair_enabled=True, v2_enabled=False,
    ) == expected


@pytest.mark.parametrize("fractured", [False, True], ids=["standard", "fractured"])
def test_envelope_live_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fractured: bool) -> None:
    path = tmp_path / "agy.json"
    path.write_text(json.dumps({
        _FLAGS[0]: True, "BRIDGE_TOOL_JSON_REPAIR_ENABLED": True, "BRIDGE_TOOL_CONTRACT_V2_ENABLED": False,
    }))
    monkeypatch.setenv(_AGY, str(path))
    monkeypatch.setenv("BRIDGE_GIT_HEAD_SHA", "a" * 40)  # Не запускать git для диагностики.
    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "off")
    env = {_AGY: str(path)}
    store = AgyFlagSnapshotStore(env=env)
    policy = live.load_live_turn_policy(env=env)
    assert store.current().repair_enabled and policy.envelope_reconstruct_enabled
    bridge = live.build_agy_live_bridge(
        emulate_tools=True, sse_writer=lambda *_: True, tool_schemas=_schemas(),
        flag_store=store, turn_policy=policy,
    )
    raw = _FRACTURED if fractured else '{"arguments":' + _FRACTURED
    assert bridge.on_sse_event("content", f"<tool_call>{raw}</tool_call>")
    (published,) = bridge.finalize().tool_calls
    assert published.function.name == "read_demo"
    assert json.loads(published.function.arguments) == {"path": "/tmp/a"}


@pytest.mark.parametrize("enabled,repair,v2", [(False, True, False), (True, False, False),
                                               (True, True, True)])
def test_envelope_kill_switches(enabled: bool, repair: bool, v2: bool) -> None:
    result = reconstruct_tool_call(_FRACTURED, _schemas(), enabled=enabled,
                                   json_repair_enabled=repair, v2_enabled=v2)
    assert result.outcome == "not_applicable" and result.call is None


@pytest.mark.parametrize(("raw", "reason"), [
    (_WRONG_CLOSE, "wrong_close_tag"),
    (_FRACTURED.replace('"path"', '"path":"b","path"'), "duplicate_key"),
    ('{"name":"read_demo","arguments":{"name":"other","path":"a"}}', "top_nested_name_conflict"),
    (_FRACTURED.replace('"path"', '"name":"other","path"'), "name_conflict"),
    ('{"arguments":{"name":"/tmp/a"}}', "path_as_name"),
    (_FRACTURED.replace("read_demo", "/tmp/a"), "path_as_name"),
    (_FRACTURED.replace("read_demo", "undeclared"), "undeclared_tool"),
    (_FRACTURED.replace('"path"', '"extra":1,"path"'), "undeclared_argument"),
    pytest.param(_FRACTURED, "undeclared_tool", id="missing_schema"),
    (_FRACTURED.replace('"/tmp/a"', "NaN"), "non_finite_number"),
    (_FRACTURED.replace('"/tmp/a"', "Infinity"), "non_finite_number"),
    (_FRACTURED + " trailing prose", "invalid_suffix"),
])
def test_envelope_terminal_reject(raw: str, reason: str, monkeypatch: pytest.MonkeyPatch) -> None:
    schemas = None if raw == _FRACTURED else _schemas()
    result = reconstruct_tool_call(raw, schemas, enabled=True, json_repair_enabled=True)
    assert result.outcome == "reject" and result.reason == reason and result.call is None
    tolerant = Mock(side_effect=AssertionError("terminal rejection reached tolerant repair"))
    monkeypatch.setattr(tool_emulation, "_loads_tolerant", tolerant)
    assert tool_emulation._parse_tool_call_block(
        raw, schemas, envelope_reconstruct_enabled=True, json_repair_enabled=True, v2_enabled=False,
    ) is None
    tolerant.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_correlation_single_record(enabled: bool, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=live.__name__)
    policy = AgyTurnPolicy(generation=17, diagnostics_enabled=enabled)
    fields = {"req_id": "req-7", "lane": "fast_pool", "outcome": "completed"}
    live.log_turn_outcome_correlation(policy, **fields)
    if not enabled:
        assert not caplog.records
        return
    (record,) = caplog.records
    assert record.getMessage().startswith("agy_turn_outcome_correlation ")
    assert {**fields, "generation": 17}.items() <= vars(record).items()


def test_correlation_cold_error_parity(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=live.__name__)
    exc = ValueError("private message " * 50)
    for enabled in (False, True):
        policy = AgyTurnPolicy(generation=8, diagnostics_enabled=enabled)
        assert live.format_cold_live_invalidated_err(exc, req_id="req-8", policy=policy) == str(exc)[:500]
        assert len(caplog.records) == int(enabled)
    assert "private message" not in caplog.text
    assert "lane=cold outcome=live_invalidated generation=8" in caplog.messages[0]


def test_modularity_invariants() -> None:
    root = Path(__file__).resolve().parents[1]
    budgets = {
        "core/agy_flag_config.py": 300, "core/agy_turn_policy.py": 240,
        "core/tool_envelope_reconstruct.py": 280, "core/tool_emulation.py": 2260,
        "adapters/stdio_drivers/agy_frame_policy.py": 250,
        "adapters/stdio_drivers/agy_driver.py": 351,
        "adapters/stdio_drivers/agy_pool_usage.py": 180,
        "adapters/agy_live_bridge.py": 300, "adapters/agy_runtime.py": 434,
        "core/agy_resident_chunking.py": 260,
        "adapters/stdio_drivers/agy_stream_driver.py": 300,
        "adapters/stdio_drivers/agy_pool_delivery.py": 280,
        "adapters/stdio_drivers/agy_pool_session.py": 300,
    }
    new = {"agy_turn_policy", "tool_envelope_reconstruct", "agy_resident_chunking",
           "agy_frame_policy", "agy_pool_usage", "agy_pool_delivery"}
    for path, limit in budgets.items():
        source = (root / path).read_bytes()
        assert source.count(b"\n") <= limit, path
        if Path(path).stem not in new:
            continue
        for node in ast.walk(ast.parse(source, filename=path)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.end_lineno and node.end_lineno - node.lineno + 1 <= 40, (path, node.name)
            if path.startswith("core/") and isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [node.module] if isinstance(node, ast.ImportFrom) and node.module else [
                    alias.name for alias in node.names
                ]
                for name in names:
                    assert name.split(".")[0] not in {"adapters", "server", "bridges"}, (path, name)
