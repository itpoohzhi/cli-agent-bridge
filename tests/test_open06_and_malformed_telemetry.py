"""OPEN-06 (дубли ключей, MCP required) и OPEN-02/03 (телеметрия malformed-блока)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from core import runtime_build_info
from core import tool_block_telemetry as tbt
from core import turn_dispatch
from core.backend_adapter import TurnEvent, TurnResult
from core.log_redaction import redact_log_text
from core.request_id import current_request_id
from core.stdio_resident.mcp_tool_capture import McpToolCaptureSession, McpToolCaptureSpec
from core.tool_block_parsing import format_malformed_tool_block_log, loads_tolerant_json
from core.tool_block_telemetry import (
    DuplicateJsonKeyError,
    bind_tool_block_telemetry,
    classify_malformed_block,
    current_tool_block_telemetry,
    loads_strict_no_dups,
    resolve_head_sha,
)

_HEAD_SHA = "8d1b6c0657d160e86c8b098a13861571a0666161"
_ENV_SHA = "eb871bf2" + "0123456789abcdef" * 2
_REQ_ID = "req-w0-dispatch-000001"
_RAW_BLOCK = '{"name":"bash","arguments":{}'

_DUP_PAYLOADS = (
    '{"name":"bash","arguments":{"command":"ls","command":"rm -rf /"}}',
    '{"name":"read","name":"bash","arguments":{}}',
    '{"name":"bash","arguments":{"env":[{"k":1,"k":2}]}}',
    # Дубликат рядом с дефектом, который умеют чинить fallback-ветки.
    '{"name":"bash","arguments":{"command":"ls","command":"id"}};',
    '{"name":"bash","arguments":{"command":"ls","command":"id"},}',
    '{"name":"read","name":"bash","arguments":{},}',
    '{"name":"read","name":"bash","arguments":{}',
    '{"name":"bash","arguments":{"command":"ls","command":"id"}} noise',
    '{"name":"bash","arguments":{"command":"a\\\'b","command":"id"}}',
)


def _clear_head_sha_cache() -> None:
    clear = getattr(resolve_head_sha, "cache_clear", None)
    if callable(clear):
        clear()


@pytest.fixture(autouse=True)
def _fresh_head_sha(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("BRIDGE_GIT_HEAD_SHA", raising=False)
    _clear_head_sha_cache()
    yield
    _clear_head_sha_cache()


@pytest.mark.parametrize("repair", [False, True])
@pytest.mark.parametrize("payload", _DUP_PAYLOADS)
def test_loads_tolerant_json_rejects_duplicate_keys(payload: str, repair: bool) -> None:
    with pytest.raises(ValueError):
        _ = loads_tolerant_json(payload, json_repair_enabled=repair)


@pytest.mark.parametrize("repair", [False, True])
def test_duplicate_key_is_reported_as_such(repair: bool) -> None:
    with pytest.raises(DuplicateJsonKeyError, match="duplicate JSON key: 'command'"):
        _ = loads_tolerant_json(_DUP_PAYLOADS[0], json_repair_enabled=repair)
    with pytest.raises(DuplicateJsonKeyError, match="duplicate JSON key"):
        _ = loads_strict_no_dups('{"a":{"b":1,"b":1}}')


def test_valid_json_and_pr389_repairs_still_pass() -> None:
    expected = {"name": "bash", "arguments": {"command": "ls"}}
    valid = '{"name":"bash","arguments":{"command":"ls"}}'
    assert loads_tolerant_json(valid) == expected
    siblings = '{"a":{"k":1},"b":{"k":2}}'
    assert loads_tolerant_json(siblings) == {"a": {"k": 1}, "b": {"k": 2}}
    missing_brace = valid[:-1]
    assert loads_tolerant_json(missing_brace, json_repair_enabled=True) == expected
    prose = valid + "\n\nThen I will check the output."
    assert loads_tolerant_json(prose, json_repair_enabled=True) == expected


def _schema(shape: str) -> dict[str, Any]:
    params: dict[str, Any] = {
        "type": "object",
        "properties": {"command": {"type": "string"}, "cwd": {"type": "string"}},
        "required": ["command", "cwd"],
    }
    if shape == "flat":
        return params
    if shape == "parameters":
        return {"name": "bash", "parameters": params}
    return {"type": "function", "function": {"name": "bash", "parameters": params}}


def _call(session: McpToolCaptureSession, arguments: Any) -> dict[str, Any]:
    response = session.handle_rpc_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "bash", "arguments": arguments}}
    )
    assert response.body is not None
    return response.body


@pytest.mark.parametrize("shape", ["flat", "parameters", "function"])
def test_mcp_required_arguments(shape: str) -> None:
    session = McpToolCaptureSession(McpToolCaptureSpec.create({"bash": _schema(shape)}))
    error = _call(session, {"command": "ls"})["error"]
    assert error == {"code": -32602, "message": "missing required arguments: cwd"}
    error = _call(session, "{}")["error"]
    assert error["message"] == "missing required arguments: command, cwd"
    assert session.has_captured_calls() is False
    assert "result" in _call(session, {"command": "ls", "cwd": "."})
    assert session.has_captured_calls() is True


@pytest.mark.parametrize(
    "arguments",
    ['{"command":"ls","command":"id","cwd":"."}', '{"command":"ls","cwd":".","x":{"a":1,"a":2}}'],
)
def test_mcp_rejects_duplicate_keys_in_string_arguments(arguments: str) -> None:
    session = McpToolCaptureSession(McpToolCaptureSpec.create({"bash": _schema("flat")}))
    assert _call(session, arguments)["error"]["code"] == -32602
    assert session.has_captured_calls() is False


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        ('{"a":1,"a":2}', "duplicate_key"),
        ('{"name":"bash","arguments":{"command":"ls"}', "missing_outer_brace"),
        ('```json\n{"name":"bash","arguments":{}\n```', "missing_outer_brace"),
        ('{"name":"bash","arguments":{}} and more', "trailing_after_json"),
        ('{"name":"bash","arguments":{}}</tool>', "wrong_close_tag"),
        ('{"name":"bash","arguments":{},</invoke>', "wrong_close_tag"),
        ('{"name":"bash","arguments":{"c":"a\\qb"}}', "invalid_escape"),
        ('{"name":"bash","arguments":{"c":"abc', "unterminated_string"),
        ('"arguments":{"c":1}}', "lost_prefix"),
        ('bash "name": 1', "lost_prefix"),
        ('{"name" "bash"}', "other_syntax"),
        ('{"name":"write","arguments":{"c":"</invoke>"},}', "other_syntax"),
    ],
)
def test_classify_malformed_block(block: str, expected: str) -> None:
    assert classify_malformed_block(block) == expected


def _patch_git_resolver(monkeypatch: pytest.MonkeyPatch, resolver: Any) -> None:
    """Подменяет `resolve_git_head_sha` в SSOT-модуле и в импортированном алиасе телеметрии."""
    monkeypatch.setattr(runtime_build_info, "resolve_git_head_sha", resolver, raising=False)
    if getattr(tbt, "resolve_git_head_sha", None) is not None:
        monkeypatch.setattr(tbt, "resolve_git_head_sha", resolver, raising=False)


def _suffix_fields() -> dict[str, str]:
    fmt = getattr(tbt, "format_malformed_tool_block_suffix", None) or tbt.format_malformed_telemetry_suffix
    suffix = fmt(_RAW_BLOCK)
    return dict(part.split("=", 1) for part in suffix.split(" ") if "=" in part)


def test_log_has_telemetry_fields_and_unbound_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_git_resolver(monkeypatch, lambda *_a, **_kw: _HEAD_SHA)
    out = format_malformed_tool_block_log(_RAW_BLOCK)
    digest = hashlib.sha256(_RAW_BLOCK.encode()).hexdigest()[:8]
    baseline = (
        f"malformed tool_call block raw={_RAW_BLOCK} class=missing_outer_brace block_sha8={digest} "
        "adapter=- model=- req_id=- repair=- head_sha=-"
    )
    if out == baseline:
        raise AssertionError("MT_SHA_BASELINE_ONLY")
    assert out == (
        f"malformed tool_call block raw={_RAW_BLOCK} class=missing_outer_brace block_sha8={digest} "
        f"adapter=- model=- req_id=- repair=- head_sha={_HEAD_SHA[:8]}"
    )


def test_log_uses_bound_context_and_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_GIT_HEAD_SHA", "eb871bf2")
    with bind_tool_block_telemetry(
        adapter="muse", model="claude-sonnet-4-5-20250929",
        req_id="chatcmpl-3f2a9c1e8b7d4a6f9e0c1b2a3d4e5f60", repair_enabled=True,
    ):
        out = format_malformed_tool_block_log("{oops")
        assert " adapter=muse model=claude-sonnet-4-5-20250929 " in out
        assert " req_id=chatcmpl-3f2a9c1e8b7d4a6f9e0c1b2a3d4e5f60 " in out
        assert out.endswith(" repair=on head_sha=eb871bf2")
    with bind_tool_block_telemetry(repair_enabled=False):
        assert " repair=off " in format_malformed_tool_block_log("{oops")
    assert current_tool_block_telemetry.get().adapter == "-"
    assert " adapter=- " in format_malformed_tool_block_log("{oops")


def test_log_redacts_secrets_and_sanitizes_context() -> None:
    secret = "sk-proj-leak_me_1234567890"
    raw = f'{{"name":"bash","arguments":{{"api_key":"{secret}"}}'
    with bind_tool_block_telemetry(adapter="a b\nclass=spoof", model=secret, req_id=f"Bearer {secret}"):
        out = format_malformed_tool_block_log(raw, redact_fn=redact_log_text)
    assert secret not in out and "leak_me" not in out
    assert "\n" not in out
    assert " adapter=a_b_class_spoof model=*** req_id=*** " in out


def test_req_id_explicit_wins_and_falls_back_to_context() -> None:
    token = current_request_id.set("req-ctx-fallback-0001")
    try:
        with bind_tool_block_telemetry(req_id="req-explicit-0001"):
            assert _suffix_fields()["req_id"] == "req-explicit-0001"
        with bind_tool_block_telemetry(req_id=""):
            assert _suffix_fields()["req_id"] == "req-ctx-fallback-0001"
    finally:
        current_request_id.reset(token)


def test_bind_restores_parent_contextvar() -> None:
    parent = tbt.ToolBlockTelemetryContext(
        adapter="parent-adapter", model="parent-model", req_id="req-parent-0001", repair_enabled=True
    )
    token = current_tool_block_telemetry.set(parent)
    try:
        with bind_tool_block_telemetry(adapter="child-adapter", model="child-model", req_id="req-child-0001"):
            assert current_tool_block_telemetry.get().adapter == "child-adapter"
        assert current_tool_block_telemetry.get() is parent
    finally:
        current_tool_block_telemetry.reset(token)


def test_head_sha_env_override_beats_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_git_resolver(monkeypatch, lambda *_a, **_kw: _HEAD_SHA)
    monkeypatch.setenv("BRIDGE_GIT_HEAD_SHA", _ENV_SHA)
    head = _suffix_fields()["head_sha"]
    assert head.startswith(_ENV_SHA[:8])
    assert _HEAD_SHA[:8] not in head


def test_head_sha_unknown_is_cached_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def _resolver(*_a: Any, **_kw: Any) -> str:
        calls.append(1)
        return "unknown"

    _patch_git_resolver(monkeypatch, _resolver)
    first = _suffix_fields()["head_sha"]
    assert first == "unknown"
    assert _suffix_fields()["head_sha"] == first
    assert len(calls) == 1, "resolver вызывается один раз до cache_clear()"
    _clear_head_sha_cache()
    assert _suffix_fields()["head_sha"] == first


def _run_dispatch_with_telemetry(monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, str]]) -> None:
    adapter = SimpleNamespace(id="w0-stub", kind="stdio_resident", adapter_api=2)

    def _spi(_adapter: Any, _turn: Any, _sse: Any = None, *, registry: Any = None) -> TurnResult:
        del registry
        seen.append(_suffix_fields())
        return TurnResult(state="done", rc=0, text="ok", events=(TurnEvent("content", "ok"),))

    limits = SimpleNamespace(invoke_normalization_enabled=False, repetition_guard_enabled=False)
    srv = SimpleNamespace(
        BACKENDS={"w0-stub": adapter},
        TURN_MANAGER=None,
        BRIDGE_SANITIZE_TOOL_CALLS=False,
        PassthroughLimits=SimpleNamespace(from_env=lambda: limits),
        finalize_turn=lambda raw, _emulate, **_kw: raw,
        _log=lambda _msg: None,
        _client_gone=lambda _conn: False,
    )
    monkeypatch.setattr(turn_dispatch, "_server_module", lambda _handler: srv)
    monkeypatch.setattr(turn_dispatch, "spi_v2_dispatch", _spi)
    ctx: dict[str, Any] = {
        "backend": "w0-stub", "model": "w0-model-synthetic", "effort": "high", "prompt": "hi",
        "tag": "w0", "rid": _REQ_ID, "request_id": _REQ_ID, "emulate_tools": True,
        "rpc": {"system": "", "runnable": True, "items": []}, "images": [],
    }
    _ = turn_dispatch.dispatch_turn(SimpleNamespace(connection=None), ctx, None, None)


def test_dispatch_binds_native_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, str]] = []
    token = current_request_id.set(_REQ_ID)
    try:
        _run_dispatch_with_telemetry(monkeypatch, seen)
    finally:
        current_request_id.reset(token)
    assert seen, "spi_v2_dispatch не вызван"
    fields = seen[0]
    if fields.get("adapter") == "-" and fields.get("model") == "-":
        raise AssertionError("MT_DISPATCH_BASELINE_ONLY")
    for name in ("adapter", "model", "req_id", "repair"):
        assert fields.get(name) not in (None, "", "-"), (name, fields)
