"""L2: контракт `(HTTP 502)` в SSE error message и regex-совместимость с dsh-llm-pi-ai."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from core.tool_call_schema_policy import ToolCallLimitExceededError
from core.tool_emulation import LiveParserError, StreamNormalizer
from core.tool_json_repair_policy import TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY
from core.tool_post_call_policy import PostCallPolicy
from core.tool_turn_taxonomy import ToolTurnErrorKind, build_tool_turn_error_body

# Зеркало regex-классификатора из dsh-llm-pi-ai/src/stream.ts:76-98
_LEADING_HTTP_STATUS_RE = re.compile(r"^[45]\d\d\b")
_CLIENT_4XX_RE = re.compile(r"\b(?:400|401|403|413|429)\b")
_SERVER_5XX_RE = re.compile(r"\b5\d\d\b")


def _classify_pi_ai_like(message: str) -> str:
    """Моделирует классификацию APIError(status=undefined, {message}) в stream.ts."""
    leading = _LEADING_HTTP_STATUS_RE.match(message)
    status_source = leading.group(0) if leading is not None else message
    if _CLIENT_4XX_RE.search(status_source):
        return "CLIENT"
    if _SERVER_5XX_RE.search(status_source):
        return "SERVER"
    return "PI_AI_ERROR"


def _write_flag(path: Path, value: object) -> None:
    _ = path.write_text(
        json.dumps({TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY: value}), encoding="utf-8"
    )


def test_default_disabled_preserves_legacy_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv(TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY, raising=False)

    body = build_tool_turn_error_body("malformed tool_call block raw={bad}")
    assert body["message"] == "upstream emitted a malformed tool call"
    assert body["type"] == ToolTurnErrorKind.PARSE_ERROR.value
    assert body["code"] == 502
    assert body["error_class"] == ToolTurnErrorKind.MALFORMED_JSON.value


def test_enabled_adds_http502_marker_matching_stream_ts_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv(TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY, raising=False)
    _write_flag(cfg, True)

    for err_text, expected_type in (
        ("malformed tool_call block raw={bad}", ToolTurnErrorKind.PARSE_ERROR.value),
        ("malformed_json: invalid JSON syntax", ToolTurnErrorKind.MALFORMED_JSON.value),
    ):
        body = build_tool_turn_error_body(err_text)
        msg = str(body["message"])
        assert msg == "upstream emitted a malformed tool call (HTTP 502)"
        assert body["type"] == expected_type
        assert body["code"] == 502
        assert body["error_class"] == ToolTurnErrorKind.MALFORMED_JSON.value
        assert _LEADING_HTTP_STATUS_RE.match(msg) is None
        assert _CLIENT_4XX_RE.search(msg) is None
        assert _SERVER_5XX_RE.search(msg) is not None
        assert _classify_pi_ai_like(msg) == "SERVER"


def test_restartless_dynamic_config_toggle_and_explicit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv(TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY, raising=False)

    _write_flag(cfg, False)
    assert (
        build_tool_turn_error_body("malformed tool_call block")["message"]
        == "upstream emitted a malformed tool call"
    )
    assert (
        build_tool_turn_error_body(
            "malformed tool_call block", include_http502_marker=True
        )["message"]
        == "upstream emitted a malformed tool call (HTTP 502)"
    )

    _write_flag(cfg, True)
    assert (
        build_tool_turn_error_body("malformed tool_call block")["message"]
        == "upstream emitted a malformed tool call (HTTP 502)"
    )
    assert (
        build_tool_turn_error_body(
            "malformed tool_call block", include_http502_marker=False
        )["message"]
        == "upstream emitted a malformed tool call"
    )

    # Не дублирует маркер, если `(HTTP 502)` уже присутствует в сообщении
    body_nodup = build_tool_turn_error_body(
        "malformed tool_call block",
        provider_label="upstream (HTTP 502)",
        include_http502_marker=True,
    )
    assert str(body_nodup["message"]).count("(HTTP 502)") == 1


@pytest.mark.parametrize(
    ("error_text", "is_loop", "limit_err", "expected_kind"),
    [
        ("unauthorized tool 'rm_rf': forbidden", False, None, ToolTurnErrorKind.UNAUTHORIZED_TOOL),
        ("", False, ToolCallLimitExceededError("calls", 5, 5), ToolTurnErrorKind.LIMIT_EXCEEDED),
        ("loop detected", True, None, ToolTurnErrorKind.REPETITION_LOOP),
        ("tool call stalled: stream timed out", False, None, ToolTurnErrorKind.STALLED_TOOL_CALL),
        ("unclosed tool_call block", False, None, ToolTurnErrorKind.PARSE_ERROR),
        ("truncated_tool_call: unexpected EOF", False, None, ToolTurnErrorKind.TRUNCATED_TOOL_CALL),
    ],
)
def test_non_malformed_classes_never_get_http502_marker(
    error_text: str,
    is_loop: bool,
    limit_err: ToolCallLimitExceededError | None,
    expected_kind: ToolTurnErrorKind,
) -> None:
    body = build_tool_turn_error_body(
        error_text,
        is_repetition_loop=is_loop,
        limit_error=limit_err,
        include_http502_marker=True,
    )
    msg = str(body["message"])
    assert body["type"] == expected_kind.value
    assert "(HTTP 502)" not in msg
    assert _SERVER_5XX_RE.search(msg) is None


def test_committed_sse_error_chunk_emits_retryable_server_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L2: после коммита 1-го tool_call битый 2-й блок даёт SSE error chunk с `(HTTP 502)`."""
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    _write_flag(cfg, True)

    norm = StreamNormalizer(strict_live=True)
    norm.configure_post_call_policy(PostCallPolicy(json_repair_enabled=True))
    first_call = '<tool_call>{"name":"todo_write","arguments":{"todos":[{"content":"step1"}]}}</tool_call>'
    broken_second = '<tool_call>{"name":"bash","arguments":{"command":"echo "hi"","description":"run "task""}}</tool_call>'

    norm.feed_text(first_call)
    assert len(norm.tool_calls) == 1
    sse_frames = [
        f"data: {json.dumps({'choices': [{'delta': {'tool_calls': norm.tool_calls}}]})}\n\n"
    ]

    with pytest.raises(LiveParserError) as exc_info:
        norm.feed_text(broken_second)

    err_body = build_tool_turn_error_body(str(exc_info.value)[:500])
    sse_frames.append(f"data: {json.dumps({'error': err_body}, ensure_ascii=False)}\n\n")
    sse_frames.append("data: [DONE]\n\n")

    err_line = sse_frames[1]
    assert err_line.startswith("data: ") and err_line.endswith("\n\n")
    wire = json.loads(err_line[len("data: ") :].strip())
    assert wire["error"]["message"] == "upstream emitted a malformed tool call (HTTP 502)"
    assert wire["error"]["code"] == 502
    assert wire["error"]["type"] == "tool_call_parse_error"
    assert wire["error"]["error_class"] == "malformed_json"
    assert _classify_pi_ai_like(str(wire["error"]["message"])) == "SERVER"
    assert sse_frames[-1] == "data: [DONE]\n\n"
