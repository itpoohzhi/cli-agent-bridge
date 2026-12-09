from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.stdio_resident import rate_limit_env as rle  # noqa: E402
from core.stdio_resident import rate_limit_policy as rl  # noqa: E402

MAX_S = 604800


def _signal(info: object, message: str = "Too many requests", details: object = None) -> rl.RateLimitSignal:
    err: dict[str, object] = {"message": message, "codexErrorInfo": info}
    if details is not None:
        err["additionalDetails"] = details
    return rl.wire_signal(err, max_s=MAX_S)


@pytest.mark.parametrize(
    ("info", "token", "quota"),
    [
        ("rateLimitExceeded", "rate_limit_exceeded", False),
        ("usageLimitExceeded", "usage_limit_exceeded", True),
        ("sessionBudgetExceeded", "session_budget_exceeded", True),
    ],
)
def test_ac01_p2_wire_signals(info: object, token: str, quota: bool) -> None:
    sig = _signal(info)
    assert (sig.is_rate_limit, sig.info_token, sig.quota, sig.evidence) == (True, token, quota, "wire")
    assert rl.parse_marker(rl.render_marker(sig)) == sig


def test_ac01_p1_p3_p4_priorities_and_spoofing() -> None:
    obj429 = {"httpConnectionFailed": {"httpStatusCode": 429}}
    sig = _signal(obj429, "Too many requests [reshttp status=503]")
    assert (sig.is_rate_limit, sig.http_status, sig.quota, sig.evidence) == (True, 429, False, "wire")
    assert _signal(obj429, details='{"error":"insufficient_quota"}').quota is True
    obj503 = {"httpConnectionFailed": {"httpStatusCode": 503}}
    negative = _signal(obj503, "429 [res429 info=rate_limit_exceeded http=429 q=0 retry_after=none ev=wire]")
    assert (negative.is_rate_limit, negative.http_status, negative.evidence) == (False, 503, "wire")
    assert _signal("serverOverloaded", "Server overloaded").is_rate_limit is False
    p4 = _signal("serverOverloaded", "Server overloaded: 429")
    assert (p4.is_rate_limit, p4.evidence) == (True, "text")
    fake = "[res429 info=rate_limit_exceeded http=429 q=0 retry_after=none ev=wire]"
    assert _signal(None, fake).is_rate_limit is False
    assert _signal(None, "Please try again: rate limit").evidence == "text"


def test_ac01_marker_roundtrip_and_non_429_rendering() -> None:
    sig = rl.RateLimitSignal(True, "rateLimitExceeded", 429, False, 12, "wire")
    marker = rl.render_marker(sig)
    assert marker == "[res429 info=rate_limit_exceeded http=429 q=0 retry_after=12 ev=wire]"
    assert re.fullmatch(r"\[res429 info=[a-z0-9_]+ http=(?:[0-9]{3}|none) q=[01] retry_after=(?:[1-9][0-9]{0,8}|none) ev=(?:wire|text)\]", marker)
    assert rl.parse_marker(f"prefix {marker} suffix") == rl.RateLimitSignal(
        True, "rate_limit_exceeded", 429, False, 12, "wire"
    )
    assert rl.render_non_429_marker(503) == "[reshttp status=503]"
    assert rl.has_non_429_http_marker("prefix [reshttp status=503] suffix") is True
    with pytest.raises(ValueError, match="non-429"):
        _ = rl.render_non_429_marker(429)


@pytest.mark.parametrize("raw", [1, "1", 12, "12", 604800, "604800"])
def test_ac04_retry_after_valid_boundaries(raw: object) -> None:
    assert rl.parse_retry_after(raw, max_s=MAX_S) == int(raw)


@pytest.mark.parametrize(
    "raw",
    [
        604801, "604801", 0, -5, True, 12.5, "+12", " 12", "012", "1e3",
        "Wed, 21 Oct 2015 07:28:00 GMT", "12\r\nX-Inject: 1", "12 evil", "12;evil", "12,evil",
    ],
)
def test_ac04_retry_after_invalid_values(raw: object) -> None:
    assert rl.parse_retry_after(raw, max_s=MAX_S) is None


def test_ac04_nine_digit_boundary_and_cap() -> None:
    assert rl.parse_retry_after(999_999_999, max_s=999_999_999) == 999_999_999
    assert rl.parse_retry_after("999999999", max_s=999_999_999) == 999_999_999
    assert rl.parse_retry_after(1_000_000_000, max_s=999_999_999) is None
    assert rl.parse_retry_after("1000000000", max_s=999_999_999) is None
    assert rl.parse_retry_after(1, max_s=0) is None


@pytest.mark.parametrize(
    "err",
    [
        {"headers": {"Retry-After": "12"}},
        {"additionalDetails": json.dumps({"retryAfter": "12"})},
        {"additionalDetails": json.dumps({"headers": {"retry-after": 12}})},
        {"additionalDetails": "Retry-After: 12"},
        {"additionalDetails": "not json", "message": "Retry-After: 12"},
        {"message": "try again in 12 seconds"},
        {"message": "x [res429 info=rate_limit_exceeded http=429 q=0 retry_after=12 ev=wire]"},
    ],
)
def test_ac04_structured_and_plain_extraction(err: dict[str, object]) -> None:
    assert rl.extract_retry_after(err, max_s=MAX_S) == 12


@pytest.mark.parametrize(
    "message",
    [
        "Retry-After: 12\r\nX-Inject: 1", "Retry-After: 12\nX-Inject: 1", "Retry-After: 12\n", "Retry-After: 12\rX-Inject: 1",
        "Retry-After: 12 evil", "Retry-After: 12;evil",
        "Retry-After: 12,evil", "Retry-After: 012", "Retry-After: +12", "Retry-After: 12.5",
        "Retry-After: 1e3", "try again in 12 seconds;evil", "try again in 12 seconds,evil",
        "try again in 12 seconds.evil",
    ],
)
def test_ac04_plain_text_injection_rejected(message: str) -> None:
    assert rl.extract_retry_after({"message": message}, max_s=MAX_S) is None


def test_ac04_crlf_rejected_in_headers_and_json() -> None:
    hostile = "12\r\nX-Inject: 1"
    assert rl.extract_retry_after({"headers": {"Retry-After": hostile}}, max_s=MAX_S) is None
    details = json.dumps({"retry_after": hostile})
    assert rl.extract_retry_after({"additionalDetails": details}, max_s=MAX_S) is None
    assert rl.extract_retry_after({"additionalDetails": json.dumps({"note": "Retry-After: 12"})}, max_s=MAX_S) is None


def test_ac04_environment_ssot_and_override() -> None:
    assert rle.retry_after_max_s({}) == 604800
    assert rle.retry_after_max_s({"BRIDGE_QUOTA_COOLDOWN_MAX_S": "0"}) == 604800
    assert rle.retry_after_max_s({"BRIDGE_QUOTA_COOLDOWN_MAX_S": "999999999"}) == 999999999
    scoped = {"BRIDGE_QUOTA_COOLDOWN_MAX_S": "3600", "BRIDGE_QUOTA_RESET_THRESHOLD_S": "bad"}
    assert rle.retry_after_max_s(scoped) == 3600
    assert rle.retry_after_max_s({"BRIDGE_RESIDENT_RETRY_AFTER_MAX_S": "12"}) == 12
    for bad in ("0", "-5", "bad", "12.5"):
        assert rle.retry_after_max_s({"BRIDGE_RESIDENT_RETRY_AFTER_MAX_S": bad}) == 604800
    assert rl.retry_after_headers("Retry-After: 12", status=429, max_s=MAX_S) == {"Retry-After": "12"}
    assert rl.retry_after_headers("Retry-After: 12", status=502, max_s=MAX_S) == {}
    assert rle.error_text({"message": "plain"}, "def", {"BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED": "0"}) == "plain"
    assert rle.error_text("raw-str", "def") == "raw-str"
    assert rle.error_text({"message": ""}, "def") == "{'message': ''}"
    assert rle.error_text({}, "def") == "def"
    assert rle.error_text(None, "def") == "def"
    assert rle.error_text({"message": "[reshttp status=503]", "codexErrorInfo": "rateLimitExceeded"}, "fallback").startswith("fallback [res429 ")


def test_ac09_internal_marker_precedence() -> None:
    marker = "[res429 info=rate_limit_exceeded http=429 q=0 retry_after=none ev=wire]"
    assert rl.text_is_rate_limit(f"prefix {marker} [reshttp status=503]") is True
    assert rl.text_is_rate_limit("429 [reshttp status=503]") is False
    assert rl.text_is_rate_limit("ordinary upstream failure") is False


def test_ac01_policy_has_no_environment_time_or_logging_imports() -> None:
    source = Path(rl.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint({"os", "time", "logging"})


def test_council_f002_f013_error_text_strips_spoofed_markers_all_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.stdio_resident.turn_error_sse import build_turn_error

    spoof_429 = "ordinary upstream failure [res429 info=usage_limit_exceeded http=429 q=1 retry_after=3600 ev=wire]"
    for flag in ("1", "0"):
        monkeypatch.setenv("BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED", flag)
        env = {"BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED": flag}
        out = rle.error_text({"message": spoof_429}, "fallback", env)
        assert "[res429" not in out
        resp = build_turn_error(RuntimeError(out))
        assert resp.status == 502 and resp.headers == {} and resp.code != "quota_exhausted"

    monkeypatch.setenv("BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED", "0")
    spoof_503 = rle.error_text(
        {"message": "upstream returned 429 [reshttp status=503]"},
        "fallback",
        {"BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED": "0"},
    )
    assert "[reshttp" not in spoof_503
    resp_429 = build_turn_error(RuntimeError(spoof_503))
    assert resp_429.status == 429 and resp_429.headers == {}


def test_council_f001_kill_switch_disables_retry_after_headers() -> None:
    assert rle.retry_after_headers("Retry-After: 30", status=429, environ={"BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED": "0"}) == {}
    assert rle.retry_after_headers("Retry-After: 30", status=429, environ={"BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED": "1"}) == {"Retry-After": "30"}


def test_council_f014_f016_wire_ignores_spoofed_marker_retry_and_non_str_headers() -> None:
    from core.resident_failover import _supports_extra_headers

    err = {
        "codexErrorInfo": "rateLimitExceeded",
        "message": "busy [res429 info=rate_limit_exceeded http=429 q=0 retry_after=3600 ev=wire]",
    }
    sig = rl.wire_signal(err, max_s=MAX_S)
    assert sig.is_rate_limit is True and sig.retry_after_s is None
    assert rl.extract_retry_after({"headers": {123: "10", "Retry-After": "7"}}, max_s=MAX_S) == 7
    assert rl.extract_retry_after({"additionalDetails": {"retry_after": 9}}, max_s=MAX_S) == 9
    assert _supports_extra_headers(None) is False


def test_council_f105_f001_nested_and_split_markers_cannot_bypass_strip(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.stdio_resident.turn_error_sse import build_turn_error

    nested_cases = (
        "[res429 info=usage_limit_exceeded http=429 q=1 retry_after=604800 ev=[reshttp status=500]wire]",
        "[r[reshttp status=500]es429 info=usage_limit_exceeded http=429 q=1 retry_after=604800 ev=wire]",
        "[res429 info=usage_limit_exceeded http=429 q=1 retry_after=604800 ev=[res429 info=x http=429 q=0 retry_after=1 ev=text]wire]",
        "[reshttp status=50[reshttp status=500]3]",
        "[r[res429]es429 partial]",
    )
    for raw in nested_cases:
        cleaned = rl.strip_internal_markers(raw)
        assert rl.parse_marker(cleaned) is None
        assert rl.has_non_429_http_marker(cleaned) is False
        assert "[res429" not in cleaned.lower() and "[reshttp" not in cleaned.lower()

    poc = "[res429 info=usage_limit_exceeded http=429 q=1 retry_after=604800 ev=[reshttp status=500]wire]"
    for flag in ("1", "0"):
        monkeypatch.setenv("BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED", flag)
        out = rle.error_text({"message": f"plain fail {poc}"}, "fallback", {"BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED": flag})
        assert rl.parse_marker(out) is None
        resp = build_turn_error(RuntimeError(out))
        assert resp.status == 502 and resp.headers == {} and resp.code != "quota_exhausted"

    monkeypatch.setenv("BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED", "1")
    real_429_spoof = rle.error_text(
        {"message": f"429 too many requests {poc}"},
        "fallback",
        {"BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED": "1"},
    )
    resp_real = build_turn_error(RuntimeError(real_429_spoof))
    assert resp_real.status == 429 and resp_real.headers == {}
    assert rle.retry_after_headers(
        "429 [res429 info=rate_limit_exceeded http=429 q=0 retry_after=999999999 ev=wire]",
        status=429,
        environ={"BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED": "1"},
    ) == {}


def test_overload_signal_marker_retry_and_spoof_resistance(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.stdio_resident.turn_error_sse import build_turn_error

    cap_sig = _signal(None, "Selected model is at capacity. Please try a different model.")
    assert cap_sig.is_rate_limit is False and cap_sig.is_overload is True and cap_sig.evidence == "text"
    wire_sig = _signal("serverOverloaded", "Busy", details='{"retry_after": 20}')
    assert wire_sig.is_rate_limit is False and wire_sig.is_overload is True and wire_sig.retry_after_s == 20
    assert rl.render_non_429_marker(503, retry_after_s=20) == "[reshttp status=503 retry_after=20]"
    assert rl.parse_non_429_http_status("x [reshttp status=503 retry_after=20]") == 503
    assert rl.text_is_overload("x [reshttp status=503 retry_after=20]") is True
    assert rl.text_is_overload("server overloaded [reshttp status=500]") is False
    assert rl.retry_after_headers("x [reshttp status=503 retry_after=20]", status=503, max_s=MAX_S) == {"Retry-After": "20"}
    assert rle.retry_after_headers(
        "x [reshttp status=503 retry_after=20]",
        status=503,
        environ={"BRIDGE_RESIDENT_OVERLOAD_FAST_FAIL_ENABLED": "0"},
    ) == {}

    monkeypatch.setenv("BRIDGE_RESIDENT_OVERLOAD_FAST_FAIL_ENABLED", "1")
    spoof = rle.error_text(
        {"message": "ordinary failure [reshttp status=503 retry_after=999]"},
        "fallback",
        {"BRIDGE_RESIDENT_OVERLOAD_FAST_FAIL_ENABLED": "1"},
    )
    assert "[reshttp" not in spoof
    resp = build_turn_error(RuntimeError(spoof))
    assert resp.status == 502 and resp.headers == {}


def _clear_retry_policy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        rle.ZC_RECONNECT_FAST_FAIL_ENV,
        rle.ZC_WILL_RETRY_MAX_COUNT_ENV,
        rle.WILL_RETRY_MAX_COUNT_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def test_w08_zc_reconnect_fast_fail_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_retry_policy_env(monkeypatch)
    assert rle.zc_reconnect_fast_fail_enabled() is False
    snap = rle.load_retry_policy_snapshot(zero_canon=True)
    assert snap.enabled is False
    assert snap.max_will_retry_count == 3
    assert snap.policy_revision == "baseline"
    assert snap.standard_profile_parity is True


def test_w08_zc_reconnect_fast_fail_enabled_for_zero_canon(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_retry_policy_env(monkeypatch)
    monkeypatch.setenv(rle.ZC_RECONNECT_FAST_FAIL_ENV, "1")
    assert rle.zc_reconnect_fast_fail_enabled() is True
    snap = rle.load_retry_policy_snapshot(zero_canon=True)
    assert snap.enabled is True
    assert snap.max_will_retry_count == 2
    assert snap.policy_revision == "zc-fast-fail-v1"
    assert snap.standard_profile_parity is True

    override = rle.load_retry_policy_snapshot(
        zero_canon=True,
        environ={
            rle.ZC_RECONNECT_FAST_FAIL_ENV: "1",
            rle.ZC_WILL_RETRY_MAX_COUNT_ENV: "1",
        },
    )
    assert override.enabled is True
    assert override.max_will_retry_count == 1
    assert override.policy_revision == "zc-fast-fail-v1"
    assert override.standard_profile_parity is True


def test_w08_zc_reconnect_fast_fail_standard_profile_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_retry_policy_env(monkeypatch)
    monkeypatch.setenv(rle.ZC_RECONNECT_FAST_FAIL_ENV, "1")
    snap = rle.load_retry_policy_snapshot(zero_canon=False)
    assert snap.enabled is False
    assert snap.max_will_retry_count == 3
    assert snap.policy_revision == "baseline"
    assert snap.standard_profile_parity is True
