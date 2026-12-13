"""L1 coverage for pure CLI diagnostics."""
from __future__ import annotations

import re

import pytest

from core.cli_upstream_diag import (
    DiagConfig,
    UpstreamOutcome,
    classify_cli_upstream,
    diag_config_from_env,
    extract_stdout_error_text,
    is_watchdog_stop_reason,
    watchdog_http_status,
)


@pytest.mark.parametrize("reason", ["first_token_timeout", "idle_timeout", "absolute_cap"])
def test_watchdog_stop_reasons(reason):
    assert is_watchdog_stop_reason(True, reason)
    assert not is_watchdog_stop_reason(False, reason)
    assert watchdog_http_status(reason) == 504


@pytest.mark.parametrize("reason", ["", "child_exited", "timeout"])
def test_other_watchdog_reasons(reason):
    assert not is_watchdog_stop_reason(True, reason)
    assert watchdog_http_status(reason) == (504 if reason == "timeout" else 502)


@pytest.mark.parametrize(
    ("reason", "text", "status", "category"),
    [
        ("first_token_timeout", "", 504, "PROXY_NO_RESPONSE"),
        ("idle_timeout", "", 504, "PROXY_NO_RESPONSE"),
        ("absolute_cap", "", 504, "PROXY_NO_RESPONSE"),
        ("timeout", "", 504, "PROXY_NO_RESPONSE"),
        ("", "request timed out", 504, "PROXY_NO_RESPONSE"),
        ("", "TLS handshake failed", 504, "PROXY_NO_RESPONSE"),
        ("", "proxy no response", 504, "PROXY_NO_RESPONSE"),
        ("", "ECONNRESET", 502, "ECONNRESET"),
        ("", "connection reset by peer", 502, "ECONNRESET"),
        ("", "API Error: 429", 429, "RATE_LIMIT"),
        ("", "rate limit exceeded", 429, "RATE_LIMIT"),
        ("", "API Error: unavailable", 502, "UPSTREAM_ERROR"),
        ("", "", 502, "UPSTREAM_ERROR"),
    ],
)
def test_classification(reason, text, status, category):
    result = classify_cli_upstream(UpstreamOutcome(1, reason, text, ""), str, DiagConfig())
    assert (result.http_status, result.category) == (status, category)


@pytest.mark.parametrize(
    ("out", "expected"),
    [
        ({"result": {"is_error": True, "result": "failed"}}, "failed"),
        ({"result": {"result": "API Error: unavailable"}}, "API Error: unavailable"),
        ({"is_error": True, "error": "failed"}, "failed"),
        ({"error": "API Error: unavailable"}, "API Error: unavailable"),
        ({"result": {"result": "ordinary success"}}, ""),
        ({"result": None}, ""),
        ({"result": "invalid envelope", "error": 42}, ""),
    ],
)
def test_stdout_extraction(out, expected):
    assert extract_stdout_error_text(out) == expected


def test_empty_stderr_preserves_stdout_error():
    out = {"result": {"is_error": True, "result": "API Error: unavailable"}}
    result = classify_cli_upstream(
        UpstreamOutcome(1, "", extract_stdout_error_text(out), ""), str, DiagConfig(),
    )
    assert result.diag_tail == "API Error: unavailable"
    assert result.category == "UPSTREAM_ERROR"


def redact_canaries(text):
    return re.sub(
        r"sk-ant-[A-Za-z0-9_-]+|Bearer\s+[A-Za-z0-9._-]+|ya29\.[A-Za-z0-9._-]+",
        "[REDACTED]",
        text,
    )


def test_redacts_combined_text_before_truncation():
    secrets = ("sk-ant-seeded-secret", "Bearer seeded-token", "ya29.seeded-token")
    stderr = secrets[0] + " stderr"
    stdout = "API Error: " + " ".join(secrets[1:])
    seen = []

    def redactor(text):
        seen.append(text)
        return redact_canaries(text)

    result = classify_cli_upstream(
        UpstreamOutcome(1, "", stdout, stderr), redactor, DiagConfig(),
    )
    assert seen == [stderr + "\n" + stdout]
    assert result.diag_tail.count("[REDACTED]") == 3
    assert all(secret not in result.diag_tail for secret in secrets)
    result = classify_cli_upstream(
        UpstreamOutcome(1, "", "x" * 5000 + secrets[0], ""), redactor, DiagConfig(7),
    )
    assert seen[-1].endswith(secrets[0])
    assert result.diag_tail == "DACTED]"
    assert result.truncated


@pytest.mark.parametrize("limit", [1, 2, 4096, 10000])
def test_utf8_tail_is_bounded_and_valid(limit):
    text = "界🙂" * 2000
    result = classify_cli_upstream(
        UpstreamOutcome(1, "", text, ""), str, DiagConfig(limit),
    )
    assert len(result.diag_tail.encode("utf-8")) <= min(limit, 4096)
    assert "\ufffd" not in result.diag_tail
    assert text.endswith(result.diag_tail)
    assert result.truncated


def test_exact_limit_and_zero_limit():
    exact = classify_cli_upstream(
        UpstreamOutcome(1, "", "é" * 2048, ""), str, DiagConfig(),
    )
    assert len(exact.diag_tail.encode("utf-8")) == 4096
    assert not exact.truncated
    empty = classify_cli_upstream(
        UpstreamOutcome(1, "", "error", ""), str, DiagConfig(0),
    )
    assert empty.diag_tail == ""
    assert empty.truncated


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, DiagConfig()),
        ({"CLAUDE_DIAG_MAX_TAIL_BYTES": "bad"}, DiagConfig()),
        ({"CLAUDE_DIAG_MAX_TAIL_BYTES": "9999"}, DiagConfig()),
        ({"CLAUDE_DIAG_MAX_TAIL_BYTES": "-1"}, DiagConfig(0)),
        ({"CLAUDE_DIAG_MAX_TAIL_BYTES": "128"}, DiagConfig(128)),
        ({"CLAUDE_DIAG_V2": "true"}, DiagConfig(4096, True)),
        ({"CLAUDE_DIAG_V2": "0"}, DiagConfig()),
    ],
)
def test_environment_config(environ, expected):
    assert diag_config_from_env(environ) == expected


def test_config_is_read_again_after_environment_change():
    environ = {"CLAUDE_DIAG_V2": "1"}
    assert diag_config_from_env(environ).diag_v2_enabled
    environ["CLAUDE_DIAG_V2"] = "0"
    assert not diag_config_from_env(environ).diag_v2_enabled
