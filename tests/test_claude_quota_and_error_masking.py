"""Регрессионные тесты (W0 red-repro -> W1..W4 green) для Claude 429 и маскировки ValueError."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from core import passthrough_facade
from core.defaults import BRIDGE_TELEMETRY_MAX_FIELD_LEN
from core.quota_classifier import QuotaRules, classify_429
from core.sq_http_boundary import is_sq_boundary_error, sq_request_boundary
from core.stdio_resident import rate_limit_policy as rl
from core.stdio_resident.sse_error_bridge import DEFAULT_LOG_MAX_CHARS, SSE_ERROR_LOG_MAX_CHARS_ENV
from core.transport_settings import TransportControlError

LIVE_CLAUDE_429 = (
    "claude_error status=429: You've hit your 5-hour limit \u00b7 resets 3:10pm (Europe/Moscow)"
)
ANCHOR_MSK = datetime(2026, 12, 26, 13, 36, 9, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
EXPECTED_RESET_S = 5631.0


class _Writer:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []

    def write(self, data: bytes, /) -> int:
        self.chunks.append(data)
        return len(data)

    def flush(self) -> None:
        return None


class _FakeHandler:
    def __init__(self, *, headers_sent: bool = False) -> None:
        self.headers: dict[str, str] = {"X-Request-Id": "req_test_12345"}
        self.close_connection = False
        self._headers_already_sent = headers_sent
        self._trace = SimpleNamespace(request_id="req_test_12345")
        self._req_meta: dict[str, Any] = {"model": "claude-opus-5-6"}
        self._parsed_req: dict[str, Any] = {"model": "claude-opus-5-6"}
        self.wfile = _Writer()
        self.sent: list[tuple[int, dict[str, dict[str, str]], dict[str, str]]] = []
        self.rejected: list[tuple[int, str, str]] = []

    def _send(self, code: int, payload: dict[str, dict[str, str]], *, extra_headers: dict[str, str]) -> None:
        self.sent.append((code, payload, extra_headers))

    def _reject(self, code: int, reason: str, message: str) -> None:
        self.rejected.append((code, reason, message))


class _FakeHost:
    def __init__(self) -> None:
        self.logs: list[str] = []

    def _log(self, line: str) -> None:
        self.logs.append(line)


def _load_http_error_boundary() -> Any:
    assert importlib.util.find_spec("core.http_error_boundary") is not None, "missing core.http_error_boundary"
    return importlib.import_module("core.http_error_boundary")


def test_quota_classifier_claude_5h_limit_exact() -> None:
    rules = QuotaRules.from_config({}, env={})
    result = classify_429({}, LIVE_CLAUDE_429.encode("utf-8"), rules, now_s=ANCHOR_MSK)
    assert result.is_quota is True
    assert result.reason == "quota"
    assert result.reset_s == pytest.approx(EXPECTED_RESET_S)
    assert result.retry_allowed is False


@pytest.mark.parametrize(
    ("body", "anchor_iso", "expected_s"),
    [
        ("weekly limit reached", "2026-12-26T10:00:00+00:00", 3600.0),
        ("You've hit your daily limit", "2026-12-26T10:00:00+00:00", 3600.0),
        ("5-hour limit \u00b7 resets 12am (UTC)", "2026-12-26T23:30:00+00:00", 1800.0),
        ("5-hour limit \u00b7 resets 12:30pm (UTC)", "2026-12-26T11:30:00+00:00", 3600.0),
        ("5-hour limit \u00b7 resets 3pm (Europe/Moscow)", "2026-12-26T14:00:00+03:00", 3600.0),
    ],
)
def test_quota_classifier_weekly_and_clock_variants(body: str, anchor_iso: str, expected_s: float) -> None:
    rules = QuotaRules.from_config({}, env={})
    result = classify_429({}, body.encode("utf-8"), rules, now_s=datetime.fromisoformat(anchor_iso).timestamp())
    assert (result.is_quota, result.reason) == (True, "quota") and result.reset_s == pytest.approx(expected_s)


@pytest.mark.parametrize(
    ("anchor_iso", "body", "expected_s"),
    [
        ("2026-11-01T05:45:00Z", "5-hour limit \u00b7 resets 1:30am (America/New_York)", 2700.0),
        ("2026-11-01T05:15:00Z", "5-hour limit \u00b7 resets 1:30am (America/New_York)", 900.0),
        ("2026-11-01T06:30:00Z", "5-hour limit \u00b7 resets 1:30am (America/New_York)", 86400.0),
        ("2026-03-08T06:00:00Z", "5-hour limit \u00b7 resets 2:30am (America/New_York)", 3600.0),
        ("2026-03-08T04:00:00Z", "5-hour limit \u00b7 resets 2:30am (America/New_York)", 3600.0),
        ("2026-03-08T08:00:00Z", "5-hour limit \u00b7 resets 2:30am (America/New_York)", 3600.0),
    ],
)
def test_quota_classifier_dst_fold_and_gap(anchor_iso: str, body: str, expected_s: float) -> None:
    rules = QuotaRules.from_config({}, env={})
    anchor = datetime.fromisoformat(anchor_iso).timestamp()
    result = classify_429({}, body.encode("utf-8"), rules, now_s=anchor)
    assert (result.is_quota, result.reason) == (True, "quota") and result.reset_s == pytest.approx(expected_s)


@pytest.mark.parametrize("anchor_iso", ["2026-03-08T06:00:00Z", "2026-03-08T08:00:00Z"])
def test_quota_classifier_dst_gap_uses_configured_default(anchor_iso: str) -> None:
    rules = QuotaRules.from_config({}, env={"BRIDGE_QUOTA_COOLDOWN_DEFAULT_S": "1234"})
    body = b"5-hour limit \xc2\xb7 resets 2:30am (America/New_York)"
    result = classify_429({}, body, rules, now_s=datetime.fromisoformat(anchor_iso).timestamp())
    assert (result.is_quota, result.reason) == (True, "quota") and result.reset_s == pytest.approx(1234.0)


@pytest.mark.parametrize(
    ("body", "expected_quota"),
    [
        ("You've hit your extended enterprise weekly organization usage limit", True),
        ("You've hit your 5-hour limit", True),
        ("You've hit your limit.", True),
        ("You've hit your target. Please check rate limit", False),
        ("You've hit your target\nrate limit", False),
        ("You've -hit your limit.", False),
        ("You've a-hit your limit.", False),
        ("You've hit your limit-foo", False),
        ("You've hit your daily limit-bar.", False),
        ("You've hit your daily limit_baz", False),
        ("hit your " * 7200, False),
        ("-hit your " * 6550, False),
        ("a-hit your " * 5950, False),
    ],
)
def test_quota_classifier_hit_your_grammar_bounds(body: str, expected_quota: bool) -> None:
    rules = QuotaRules.from_config({}, env={})
    t0 = time.perf_counter()
    result = classify_429({}, body.encode("utf-8"), rules, now_s=ANCHOR_MSK)
    elapsed = time.perf_counter() - t0
    assert result.is_quota is expected_quota and elapsed < 0.01


@pytest.mark.parametrize("pattern", ["-hit your ", "a-hit your ", "hit your "])
def test_quota_classifier_hit_your_linear_scaling_64k(pattern: str) -> None:
    rules, times = QuotaRules.from_config({}, env={}), []
    for size in (16384, 32768, 65536):
        payload = (pattern * (size // len(pattern))).encode("utf-8")
        t0 = time.perf_counter()
        result = classify_429({}, payload, rules, now_s=ANCHOR_MSK)
        times.append(time.perf_counter() - t0)
        assert result.is_quota is False
    assert times[-1] < 0.01 and times[-1] <= max(0.002, times[0] * 8)


@pytest.mark.parametrize(("anchor_iso", "expected_s"), [("2026-12-26T15:10:00+03:00", 86400.0), ("2026-12-26T16:00:00+03:00", 83400.0)])
def test_quota_classifier_clock_reset_rollover_next_day(anchor_iso: str, expected_s: float) -> None:
    result = classify_429({}, LIVE_CLAUDE_429.encode("utf-8"), QuotaRules.from_config({}, env={}), now_s=datetime.fromisoformat(anchor_iso).timestamp())
    assert result.is_quota is True and result.reset_s == pytest.approx(expected_s)


def test_quota_classifier_clock_reset_clamped_to_max() -> None:
    rules = QuotaRules.from_config({}, env={"BRIDGE_QUOTA_COOLDOWN_MAX_S": "1800"})
    result = classify_429({}, LIVE_CLAUDE_429.encode("utf-8"), rules, now_s=ANCHOR_MSK)
    assert result.is_quota is True
    assert result.reset_s == 1800.0


@pytest.mark.parametrize(
    ("body", "expected_quota"),
    [
        ("5-hour limit \u00b7 resets 3:10pm (NoSuch/Zone)", True),
        ("5-hour limit \u00b7 resets 13:99pm (UTC)", True),
        ("busy resets 3:10pm (NoSuch/Zone)", False),
    ],
)
def test_quota_classifier_clock_reset_bad_tz_fallback(
    body: str, expected_quota: bool
) -> None:
    rules = QuotaRules.from_config({}, env={})
    result = classify_429({}, body.encode("utf-8"), rules, now_s=ANCHOR_MSK)
    assert result.is_quota is expected_quota
    assert result.reset_s == 3600.0


def test_quota_classifier_transient_429_unchanged() -> None:
    rules = QuotaRules.from_config({}, env={})
    result = classify_429({}, b"rate limit exceeded, try again soon", rules, now_s=ANCHOR_MSK)
    assert result.is_quota is False
    assert result.reason == "transient"


@pytest.mark.parametrize(
    "text",
    [
        LIVE_CLAUDE_429,
        "weekly limit exceeded",
        "You've hit your daily limit",
    ],
)
def test_rate_limit_policy_claude_markers_quota_exhausted(text: str) -> None:
    assert rl.canon_rate_limit_kind(text.lower()) == "quota_exhausted"


@pytest.mark.parametrize("text", ["429 too many requests", "temporarily overloaded"])
def test_rate_limit_policy_transient_429_unchanged(text: str) -> None:
    assert rl.canon_rate_limit_kind(text.lower()) == "rate_limit_transient"


def test_rate_limit_policy_no_io_imports_and_loc_budget() -> None:
    source = Path(rl.__file__).read_text(encoding="utf-8")
    assert len(source.splitlines()) <= 300
    tree = ast.parse(source)
    imports = {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert imports.isdisjoint({"os", "time", "logging"})


def test_error_boundary_sq_checkpoint_capacity_503(caplog: pytest.LogCaptureFixture) -> None:
    exc = ValueError("SQ checkpoint pending capacity exceeded")
    assert is_sq_boundary_error(exc) is True
    mod = _load_http_error_boundary()
    handler, host = _FakeHandler(), _FakeHost()
    with caplog.at_level(logging.WARNING):
        mod.handle_post_exception(handler, host, exc)
    assert handler.rejected == []
    assert len(handler.sent) == 1
    assert handler.sent[0][0] == 503
    assert handler.sent[0][2]["Retry-After"] == "5"
    assert "checkpoint_capacity_exceeded" in caplog.text


def test_error_boundary_transport_control_error_400() -> None:
    assert issubclass(TransportControlError, ValueError)
    mod = _load_http_error_boundary()
    handler, host = _FakeHandler(), _FakeHost()
    mod.handle_post_exception(handler, host, TransportControlError("transport_seed_invalid"))
    assert handler.rejected == [(400, "invalid_request", "invalid transport controls")]
    assert host.logs == []


def _assert_redacted_value_error_log(line: str, secret: str) -> None:
    expected = ("req_id=req_test_12345", "model=claude-opus-5-6", "exc_type=ValueError", "location=test_claude_quota_and_error_masking.py:")
    assert secret not in line and all(part in line for part in expected)
    match = re.search(r"msg=(.*)$", line)
    assert match is not None and len(match.group(1)) <= DEFAULT_LOG_MAX_CHARS == BRIDGE_TELEMETRY_MAX_FIELD_LEN
    assert "bad phase state" in match.group(1) and "***" in match.group(1)


@pytest.mark.parametrize(("env_val", "raw", "expected_tail"), [
    (None, ("ab " * 60)[:DEFAULT_LOG_MAX_CHARS], ("ab " * 60)[:DEFAULT_LOG_MAX_CHARS]),
    ("0", ("ab " * 60)[:DEFAULT_LOG_MAX_CHARS + 5], ("ab " * 60)[:DEFAULT_LOG_MAX_CHARS]),
    (None, "x " * 79 + " Bearer sk-edge123456789012345678901234", "x " * 79 + " *"),
    ("20", "x " * 9 + "Bearer sk-edge123456789012345678901234", "x " * 9 + "**"),
])
def test_error_boundary_log_ssot_and_redaction_order(
    monkeypatch: pytest.MonkeyPatch, env_val: str | None, raw: str, expected_tail: str
) -> None:
    monkeypatch.delenv(SSE_ERROR_LOG_MAX_CHARS_ENV, raising=False)
    if env_val is not None:
        monkeypatch.setenv(SSE_ERROR_LOG_MAX_CHARS_ENV, env_val)
    handler, host = _FakeHandler(), _FakeHost()
    _load_http_error_boundary().handle_post_exception(handler, host, ValueError(raw))
    match = re.search(r"msg=(.*)$", host.logs[0])
    assert match is not None and match.group(1) == expected_tail
    assert "sk-edge" not in host.logs[0] and "Bearer" not in host.logs[0]


@pytest.mark.parametrize("sink_fail", ["host_pre", "host_headers", "host_sq", "logger_pre"])
def test_error_boundary_log_sink_oserror_best_effort(
    monkeypatch: pytest.MonkeyPatch, sink_fail: str
) -> None:
    mod = _load_http_error_boundary()
    handler, host = _FakeHandler(headers_sent=(sink_fail == "host_headers")), _FakeHost()
    if sink_fail == "host_sq":
        sq_request_boundary(handler).commit(sse_started=True)
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")
    if sink_fail == "logger_pre":
        monkeypatch.setattr(mod._LOG, "error", _boom)
    else:
        monkeypatch.setattr(host, "_log", _boom)
    mod.handle_post_exception(handler, host, ValueError("orig_secret_boom"))
    assert handler.close_connection is True and handler.sent == []
    if sink_fail in ("host_headers", "host_sq"):
        assert handler.rejected == []
    else:
        assert handler.rejected == [(500, "internal_error", "internal server error")]
        assert (len(host.logs) == 1) if sink_fail == "logger_pre" else True


def test_error_boundary_internal_value_error_500_and_redacted_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sk-secret123456789012345678901234"
    mod = _load_http_error_boundary()
    handler, host = _FakeHandler(), _FakeHost()
    try:
        raise ValueError(f"bad phase state Bearer {secret} " + "z" * 300)
    except ValueError as caught:
        exc = caught
    with caplog.at_level(logging.ERROR):
        mod.handle_post_exception(handler, host, exc)
    assert handler.rejected == [(500, "internal_error", "internal server error")]
    assert handler.close_connection is True and len(host.logs) == 1
    _assert_redacted_value_error_log(host.logs[0], secret)
    assert secret not in caplog.text


@pytest.mark.parametrize("mode", ["headers_flag", "sq_committed"])
def test_error_boundary_headers_already_sent_closes_without_second_status(mode: str) -> None:
    mod = _load_http_error_boundary()
    handler, host = _FakeHandler(headers_sent=(mode == "headers_flag")), _FakeHost()
    if mode == "sq_committed":
        sq_request_boundary(handler).commit(sse_started=True)
    mod.handle_post_exception(handler, host, ValueError("boom_after_headers"))
    assert handler.close_connection is True
    assert handler.rejected == []
    assert handler.sent == []
    assert len(host.logs) == 1


def test_error_boundary_non_value_error_reraises() -> None:
    mod = _load_http_error_boundary()
    handler, host = _FakeHandler(), _FakeHost()
    with pytest.raises(KeyError, match="boom"):
        mod.handle_post_exception(handler, host, KeyError("boom"))


@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (ValueError("attempt_phase_transition_invalid"), 500),
        (ValueError("SQ checkpoint pending capacity exceeded"), 503),
        (TransportControlError("transport_seed_invalid"), 400),
    ],
)
def test_facade_value_error_not_masked(
    monkeypatch: pytest.MonkeyPatch, exc: Exception, expected_status: int
) -> None:
    handler, host = _FakeHandler(), _FakeHost()
    cleaned: list[object] = []

    def _begin(_h: Any, _host: Any) -> object:
        return object()

    def _read(_ctx: Any) -> bool:
        raise exc

    monkeypatch.setattr(passthrough_facade, "begin_post", _begin)
    monkeypatch.setattr(passthrough_facade, "read_post_request", _read)
    monkeypatch.setattr(passthrough_facade, "_cleanup_post", cleaned.append)
    passthrough_facade.handle_post(handler, host)
    assert len(cleaned) == 1
    if expected_status == 503:
        assert handler.sent and handler.sent[0][0] == 503
        assert handler.rejected == []
    else:
        assert handler.rejected and handler.rejected[0][0] == expected_status
        assert bool(host.logs) == (expected_status == 500)
