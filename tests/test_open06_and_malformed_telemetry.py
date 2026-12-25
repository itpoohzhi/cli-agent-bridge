"""OPEN-06 (дубли ключей, MCP required) и OPEN-02/03 (телеметрия malformed-блока)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from typing import Any

import pytest

from core.log_redaction import redact_log_text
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


@pytest.fixture(autouse=True)
def _fresh_head_sha(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("BRIDGE_GIT_HEAD_SHA", raising=False)
    resolve_head_sha.cache_clear()
    yield
    resolve_head_sha.cache_clear()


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


def test_log_has_telemetry_fields_and_unbound_defaults() -> None:
    raw = '{"name":"bash","arguments":{}'
    out = format_malformed_tool_block_log(raw)
    digest = hashlib.sha256(raw.encode()).hexdigest()[:8]
    assert out == (
        f"malformed tool_call block raw={raw} class=missing_outer_brace block_sha8={digest} "
        "adapter=- model=- req_id=- repair=- head_sha=-"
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
