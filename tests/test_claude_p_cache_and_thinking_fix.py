"""Тесты исправлений claude-p в cli-agent-bridge: (a) multi-block cache_control, (b) thinking_tokens, (c) off-rewriter."""

from __future__ import annotations

import http.client
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from typing import Any

import pytest

from core.native_turn_context import build_native_turn_payload, native_payload_scope
from core.stdio_resident import (
    claude_standby_adapter,
    claude_thinking_rewriter,
    claude_turn_wire,
    runtime_wire,
    usage_extract,
)
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver


# ---------------------------------------------------------------------------
# (a) Multi-block cache_control preservation
# ---------------------------------------------------------------------------


def test_multiblock_cache_positive_extract_and_encode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(claude_turn_wire.MULTIBLOCK_CACHE_ENV, raising=False)
    messages = [
        {"role": "system", "content": "Review system instructions"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Evidence block", "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": "Answer block"},
            ],
        },
    ]
    blocks = claude_turn_wire.extract_claude_content_blocks(messages, emulate_tools=False)
    assert blocks is not None
    assert len(blocks) == 3
    assert blocks[0] == {"type": "text", "text": "Review system instructions"}
    assert "cache_control" not in blocks[0]
    assert blocks[1] == {"type": "text", "text": "Evidence block", "cache_control": {"type": "ephemeral"}}
    assert blocks[2] == {"type": "text", "text": "Answer block"}

    raw = claude_turn_wire.encode_user_turn(
        "flat fallback",
        {"session_id": "sid-1", "claude_content_blocks": blocks},
    )
    decoded = json.loads(raw.decode("utf-8"))
    assert decoded["type"] == "user"
    assert decoded["session_id"] == "sid-1"
    assert decoded["message"]["content"] == blocks

    standby_raw = claude_standby_adapter.encode_claude_stdin_prompt(
        "flat fallback", stream_json_input=True, content_blocks=blocks
    )
    assert json.loads(standby_raw.decode("utf-8"))["message"]["content"] == blocks


def test_multiblock_cache_negative_fallbacks_and_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(claude_turn_wire.MULTIBLOCK_CACHE_ENV, raising=False)
    cached_user = {
        "role": "user",
        "content": [
            {"type": "text", "text": "Evidence", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "Answer"},
        ],
    }

    # Multi-turn falls back to None
    multi_turn = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        cached_user,
    ]
    assert claude_turn_wire.extract_claude_content_blocks(multi_turn) is None

    # emulate_tools=True falls back to None
    assert claude_turn_wire.extract_claude_content_blocks([cached_user], emulate_tools=True) is None

    # Non-text block falls back to None
    with_image = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "E", "cache_control": {"type": "ephemeral"}},
                {"type": "image", "source": {}},
            ],
        }
    ]
    assert claude_turn_wire.extract_claude_content_blocks(with_image) is None

    # No cache_control -> None (flat string is equivalent)
    no_cc = [{"role": "user", "content": [{"type": "text", "text": "plain"}]}]
    assert claude_turn_wire.extract_claude_content_blocks(no_cc) is None

    # Kill-switch =0 forces flat string
    monkeypatch.setenv(claude_turn_wire.MULTIBLOCK_CACHE_ENV, "0")
    assert claude_turn_wire.extract_claude_content_blocks([cached_user]) is None
    raw = claude_turn_wire.encode_user_turn(
        "flat prompt",
        {"claude_content_blocks": cached_user["content"]},
    )
    assert json.loads(raw.decode("utf-8"))["message"]["content"] == "flat prompt"


def test_native_payload_scope_feeds_claude_content_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(claude_turn_wire.MULTIBLOCK_CACHE_ENV, raising=False)
    body = {
        "messages": [
            {"role": "system", "content": "SYS"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "EV", "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "ANS"},
                ],
            },
        ]
    }
    np = build_native_turn_payload(body)
    assert np is not None
    with native_payload_scope(np):
        extracted = claude_turn_wire.extract_claude_content_blocks(np.to_messages_list())
    assert extracted is not None
    assert extracted[0]["text"] == "SYS"
    assert extracted[1]["cache_control"] == {"type": "ephemeral"}


# ---------------------------------------------------------------------------
# (b) Claude thinking_tokens -> reasoning_tokens telemetry
# ---------------------------------------------------------------------------


def test_claude_usage_extracts_output_tokens_details_thinking_tokens() -> None:
    frame = {
        "type": "result",
        "usage": {
            "input_tokens": 100,
            "output_tokens": 1500,
            "cache_read_input_tokens": 2000,
            "cache_creation_input_tokens": 500,
            "output_tokens_details": {"thinking_tokens": 1421},
        },
    }
    update = usage_extract.extract_claude_usage(frame)
    assert update is not None
    assert update.reasoning_tokens == 1421
    assert update.output_tokens == 1500
    assert update.cache_read_tokens == 2000


def test_claude_usage_preserves_zero_thinking_tokens_and_model_usage_fallback() -> None:
    # Falsy 0 must be preserved as 0, not None
    frame_zero = {
        "type": "result",
        "usage": {
            "input_tokens": 50,
            "output_tokens": 40,
            "output_tokens_details": {"thinking_tokens": 0},
        },
        "modelUsage": {"claude-haiku-5-5": {"thinkingTokens": 99}},
    }
    u_zero = usage_extract.extract_claude_usage(frame_zero)
    assert u_zero is not None
    assert u_zero.reasoning_tokens == 0

    # Fallback to modelUsage[*].thinkingTokens when output_tokens_details absent
    frame_fallback = {
        "type": "result",
        "usage": {"input_tokens": 50, "output_tokens": 80},
        "modelUsage": {
            "claude-haiku-5-5": {"thinkingTokens": 43},
            "ignored-bool": {"thinkingTokens": True},
        },
    }
    u_fb = usage_extract.extract_claude_usage(frame_fallback)
    assert u_fb is not None
    assert u_fb.reasoning_tokens == 43

    # Non-result frame returns None
    assert usage_extract.extract_claude_usage({"type": "stream_event", "usage": {"output_tokens": 1}}) is None


# ---------------------------------------------------------------------------
# (c) Loopback ANTHROPIC_BASE_URL rewriter for claude-haiku-5-5 + effort=off
# ---------------------------------------------------------------------------


def test_rewrite_anthropic_messages_body_unit() -> None:
    allowed = frozenset({"claude-haiku-5-5"})
    haiku_body = json.dumps({
        "model": "claude-haiku-5-5",
        "thinking": {"type": "adaptive", "display": "omitted"},
        "output_config": {"effort": "low"},
        "context_management": {"edits": []},
        "messages": [{"role": "user", "content": "hi"}],
    }).encode("utf-8")
    rewritten, changed = claude_thinking_rewriter.rewrite_anthropic_messages_body(haiku_body, allowed)
    assert changed is True
    obj = json.loads(rewritten.decode("utf-8"))
    assert obj["thinking"] == {"type": "disabled"}
    assert "output_config" not in obj
    assert "context_management" not in obj
    assert obj["messages"] == [{"role": "user", "content": "hi"}]

    # Non-allowlisted model untouched
    sonnet_body = json.dumps({
        "model": "claude-sonnet-5-5",
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "low"},
    }).encode("utf-8")
    out_s, changed_s = claude_thinking_rewriter.rewrite_anthropic_messages_body(sonnet_body, allowed)
    assert changed_s is False
    assert out_s == sonnet_body

    # Malformed JSON untouched
    bad = b"{not-json"
    out_b, changed_b = claude_thinking_rewriter.rewrite_anthropic_messages_body(bad, allowed)
    assert changed_b is False
    assert out_b == bad


def test_should_use_thinking_off_rewriter_scope_and_kill_switch() -> None:
    assert claude_thinking_rewriter.should_use_thinking_off_rewriter("claude-haiku-5-5", "off", {}) is True
    assert claude_thinking_rewriter.should_use_thinking_off_rewriter("claude-haiku-5-5", "none", {}) is True
    assert claude_thinking_rewriter.should_use_thinking_off_rewriter("claude-haiku-5-5", "low", {}) is False
    assert claude_thinking_rewriter.should_use_thinking_off_rewriter("claude-haiku-5-5", "medium", {}) is False
    assert claude_thinking_rewriter.should_use_thinking_off_rewriter("claude-haiku-5-5", "high", {}) is False
    assert claude_thinking_rewriter.should_use_thinking_off_rewriter("claude-sonnet-5-5", "off", {}) is False
    assert claude_thinking_rewriter.should_use_thinking_off_rewriter(
        "claude-haiku-5-5", "off", {claude_thinking_rewriter.OFF_REWRITER_ENABLED_ENV: "0"}
    ) is False


def test_loopback_rewriter_end_to_end_sse_and_no_secret_logging(caplog: pytest.LogCaptureFixture) -> None:
    received: list[dict[str, Any]] = []

    class _MockUpstream(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            received.append({
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": json.loads(body.decode("utf-8")),
            })
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in (b"event: ping\ndata: {}\n\n", b"event: message_stop\ndata: {}\n\n"):
                self.wfile.write(chunk)
                self.wfile.flush()

    upstream = HTTPServer(("127.0.0.1", 0), _MockUpstream)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()
    _, up_port = upstream.server_address

    rewriter = claude_thinking_rewriter.ClaudeThinkingRewriterServer({
        claude_thinking_rewriter.UPSTREAM_SCHEME_ENV: "http",
        claude_thinking_rewriter.UPSTREAM_HOST_ENV: "127.0.0.1",
        claude_thinking_rewriter.UPSTREAM_PORT_ENV: str(up_port),
        claude_thinking_rewriter.OFF_REWRITER_MODELS_ENV: "claude-haiku-5-5",
    })
    try:
        secret_tok = "Bearer test-secret-oauth-token-99999"
        host_port = rewriter.url.removeprefix("http://")
        host, port_s = host_port.split(":")
        with caplog.at_level(logging.DEBUG):
            conn = http.client.HTTPConnection(host, int(port_s), timeout=10.0)
            payload = json.dumps({
                "model": "claude-haiku-5-5",
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": "low"},
                "context_management": {"edits": []},
            }).encode("utf-8")
            conn.request(
                "POST",
                "/v1/messages?beta=true",
                body=payload,
                headers={"Content-Type": "application/json", "Authorization": secret_tok},
            )
            resp = conn.getresponse()
            data = resp.read()
            conn.close()

        assert resp.status == 200
        assert b"event: ping" in data and b"event: message_stop" in data
        assert len(received) == 1
        assert received[0]["path"] == "/v1/messages?beta=true"
        assert received[0]["auth"] == secret_tok
        assert received[0]["body"]["thinking"] == {"type": "disabled"}
        assert "output_config" not in received[0]["body"]
        assert "context_management" not in received[0]["body"]
        assert "test-secret-oauth-token-99999" not in caplog.text
    finally:
        rewriter.shutdown()
        upstream.shutdown()
        upstream.server_close()


def test_runtime_wire_prepare_spec_wires_rewriter_only_for_haiku_off(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = ClaudeStreamJsonDriver()
    iso = SimpleNamespace(active=False, cwd="", argv=lambda a, _m, _e: list(a), env=lambda e: dict(e))
    monkeypatch.setattr(claude_thinking_rewriter, "get_or_start_rewriter", lambda _env=None: "http://127.0.0.1:45678")

    # Haiku + effort=off -> sets ANTHROPIC_BASE_URL + NO_PROXY
    monkeypatch.delenv(claude_thinking_rewriter.OFF_REWRITER_ENABLED_ENV, raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    env_off = SimpleNamespace(model="claude-haiku-5-5", effort="off", cwd_norm="/tmp", fwd_env={})
    _, _, spawn_env = runtime_wire.prepare_runtime_spec(driver, env_off, ["claude"], iso)
    assert spawn_env is not None
    assert spawn_env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:45678"
    assert "127.0.0.1" in spawn_env["NO_PROXY"] and "localhost" in spawn_env["no_proxy"]

    # Haiku + effort=low -> does NOT activate rewriter
    env_low = SimpleNamespace(model="claude-haiku-5-5", effort="low", cwd_norm="/tmp", fwd_env={})
    _, _, spawn_low = runtime_wire.prepare_runtime_spec(driver, env_low, ["claude"], iso)
    assert spawn_low is None or spawn_low.get("ANTHROPIC_BASE_URL") != "http://127.0.0.1:45678"

    # Kill-switch =0 -> does NOT activate rewriter
    monkeypatch.setenv(claude_thinking_rewriter.OFF_REWRITER_ENABLED_ENV, "0")
    _, _, spawn_disabled = runtime_wire.prepare_runtime_spec(driver, env_off, ["claude"], iso)
    assert spawn_disabled is None or spawn_disabled.get("ANTHROPIC_BASE_URL") != "http://127.0.0.1:45678"


# ---------------------------------------------------------------------------
# Council regression tests: F-001, F-022, F-023, F-024
# ---------------------------------------------------------------------------


def test_f001_passthrough_cache_control_and_max_four_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(claude_turn_wire.MULTIBLOCK_CACHE_ENV, raising=False)
    # 4 plain system parts + 1 cached user block -> exact 1 cache_control, no invented ones
    plain_sys_msgs = [
        {"role": "system", "content": [{"type": "text", "text": f"S{i}"} for i in range(4)]},
        {"role": "user", "content": [{"type": "text", "text": "EV", "cache_control": {"type": "ephemeral"}}]},
    ]
    blocks = claude_turn_wire.extract_claude_content_blocks(plain_sys_msgs)
    assert blocks is not None
    assert sum(1 for b in blocks if "cache_control" in b) == 1
    assert all("cache_control" not in b for b in blocks[:4])

    # 4 cached system parts + 1 cached user block = 5 > 4 -> fail-safe fallback None
    over_cap_msgs = [
        {
            "role": "system",
            "content": [{"type": "text", "text": f"S{i}", "cache_control": {"type": "ephemeral"}} for i in range(4)],
        },
        {"role": "user", "content": [{"type": "text", "text": "EV", "cache_control": {"type": "ephemeral"}}]},
    ]
    assert claude_turn_wire.extract_claude_content_blocks(over_cap_msgs) is None


def test_f022_preserves_custom_anthropic_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(claude_thinking_rewriter.OFF_REWRITER_ENABLED_ENV, raising=False)
    monkeypatch.setattr(
        claude_thinking_rewriter,
        "get_or_start_rewriter",
        lambda _env=None: (_ for _ in ()).throw(AssertionError("must not start rewriter for custom gateway")),
    )
    child_env = {"ANTHROPIC_BASE_URL": "https://gw.internal", "ANTHROPIC_AUTH_TOKEN": "tok"}
    activated = claude_thinking_rewriter.maybe_wire_thinking_off_rewriter(child_env, "claude-haiku-5-5", "off", control_env={})
    assert activated is False
    assert child_env["ANTHROPIC_BASE_URL"] == "https://gw.internal"


def test_f023_kill_switch_honored_under_zero_canon_env_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(claude_thinking_rewriter.OFF_REWRITER_ENABLED_ENV, "0")
    monkeypatch.setattr(
        claude_thinking_rewriter,
        "get_or_start_rewriter",
        lambda _env=None: (_ for _ in ()).throw(AssertionError("kill-switch=0 must never start rewriter")),
    )
    # ZC-filtered env strips BRIDGE_CLAUDE_P_* keys
    zc_filtered = claude_standby_adapter._filter_zc_env({
        "PATH": "/usr/bin",
        claude_thinking_rewriter.OFF_REWRITER_ENABLED_ENV: "0",
    })
    assert claude_thinking_rewriter.OFF_REWRITER_ENABLED_ENV not in zc_filtered
    assert claude_thinking_rewriter.maybe_wire_thinking_off_rewriter(zc_filtered, "claude-haiku-5-5", "off") is False
    assert "ANTHROPIC_BASE_URL" not in zc_filtered

    # Also verify runtime_wire.prepare_runtime_spec with active ZC isolation
    driver = ClaudeStreamJsonDriver()
    iso = SimpleNamespace(active=True, cwd="/tmp", argv=lambda a, _m, _e: list(a), env=lambda _e: {"PATH": "/usr/bin"})
    env_off = SimpleNamespace(model="claude-haiku-5-5", effort="off", cwd_norm="/tmp", fwd_env={})
    _, _, spawn_env = runtime_wire.prepare_runtime_spec(driver, env_off, ["claude"], iso)
    assert spawn_env is not None
    assert "ANTHROPIC_BASE_URL" not in spawn_env


@pytest.mark.parametrize("flag_val", ["1", "0"])
@pytest.mark.parametrize(
    "bad_prompt",
    [
        [{"type": "text", "text": "plain without cache"}],
        [{"type": "text", "text": "ev", "cache_control": {"type": "ephemeral"}}, {"type": "image", "source": {}}],
        [{"type": "text", "text": 12345, "cache_control": {"type": "ephemeral"}}],
    ],
)
def test_f024_standby_encode_always_flattens_when_sanitizer_rejects(
    monkeypatch: pytest.MonkeyPatch, flag_val: str, bad_prompt: list[dict[str, Any]]
) -> None:
    monkeypatch.setenv(claude_turn_wire.MULTIBLOCK_CACHE_ENV, flag_val)
    raw = claude_standby_adapter.encode_claude_stdin_prompt(bad_prompt, stream_json_input=True)
    decoded = json.loads(raw.decode("utf-8"))
    assert isinstance(decoded["message"]["content"], str)
    assert '"image"' not in decoded["message"]["content"]
