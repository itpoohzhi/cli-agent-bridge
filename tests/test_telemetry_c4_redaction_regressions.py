"""Cycle 4 R4C: linear-time URL/secret redaction & ReDoS regression tests."""

from __future__ import annotations

import time

import pytest

from core.telemetry_quality import REDACTED_MARKER, classify_error_and_rate_limit, redact_sensitive_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://alice:CanaryValue@example.org", f"https://{REDACTED_MARKER}@example.org"),
        ("...https://alice:CanaryValue@example.org", f"...https://{REDACTED_MARKER}@example.org"),
        ("1.https://alice:CanaryValue@example.org", f"1.https://{REDACTED_MARKER}@example.org"),
        ("svn+ssh://u:p@h", f"svn+ssh://{REDACTED_MARKER}@h"),
        ("svn+ssh://user:pass@host/repo", f"svn+ssh://{REDACTED_MARKER}@host/repo"),
        ("https://user:p@ss:word@example.org/p", f"https://{REDACTED_MARKER}@example.org/p"),
        (
            "https://a:Canary1@h1,https://b:Canary2@h2",
            f"https://{REDACTED_MARKER}@h1,https://{REDACTED_MARKER}@h2",
        ),
        ("http.2://alice:CanaryValue@example.org:8443/v1", f"http.2://{REDACTED_MARKER}@example.org:8443/v1"),
    ],
)
def test_f001_url_credential_redaction_after_punctuation_and_digits(raw: str, expected: str) -> None:
    """F-001: URL credentials are redacted even after punctuation/digits while keeping scheme intact."""
    cleaned, changed = redact_sensitive_text(raw)
    assert changed is True and cleaned == expected
    assert "CanaryValue" not in cleaned and "Canary1" not in cleaned and "Canary2" not in cleaned
    classified, is_502 = classify_error_and_rate_limit(500, raw)
    assert is_502 is False and classified == expected


@pytest.mark.parametrize(
    ("raw", "expected", "secret"),
    [
        ("http://:s3cr3t@example.com", f"http://{REDACTED_MARKER}@example.com", "s3cr3t"),
        ("redis://:secret@localhost:6379/0", f"redis://{REDACTED_MARKER}@localhost:6379/0", "secret"),
        ("https://:pass@example.org/path", f"https://{REDACTED_MARKER}@example.org/path", "pass"),
    ],
)
def test_f004_empty_username_url_password_redaction(raw: str, expected: str, secret: str) -> None:
    """F-004: URLs with empty username and non-empty password are redacted."""
    cleaned, changed = redact_sensitive_text(raw)
    assert changed is True and cleaned == expected and secret not in cleaned
    classified, is_502 = classify_error_and_rate_limit(500, raw)
    assert is_502 is False and classified == expected and secret not in classified


@pytest.mark.parametrize(
    "raw",
    [
        "https://example.org:8080/path",
        "https://user@example.org/path",
        "https://user@example.org:8080/path",
        "https://user:@example.org/path",
        "http://user:@example.com",
        "http://[::1]:8080/path",
        "123://u:p@h",
        "...://u:p@h",
    ],
)
def test_f001_non_credential_urls_remain_unchanged(raw: str) -> None:
    """F-001/F-004: URLs without a valid scheme or non-empty password remain unchanged."""
    cleaned, changed = redact_sensitive_text(raw)
    assert changed is False and cleaned == raw


@pytest.mark.parametrize(
    ("raw", "expected", "expect_redacted"),
    [
        ("trace-eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", f"trace-{REDACTED_MARKER}", True),
        ("req-eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", f"req-{REDACTED_MARKER}", True),
        ("foo.eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", f"foo.{REDACTED_MARKER}", True),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.", REDACTED_MARKER, True),
        ("Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", REDACTED_MARKER, True),
        ("prefix_eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", "prefix_eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", False),
        ("aeyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", "aeyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", False),
        ("trace-eyJabc.eyJzdWIiOiIxIn0.c2ln", "trace-eyJabc.eyJzdWIiOiIxIn0.c2ln", False),
    ],
)
def test_f001_jwt_boundary_redaction(raw: str, expected: str, expect_redacted: bool) -> None:
    """F-001: hyphen/punctuation-prefixed JWTs are redacted; alnum/_ prefixed tokens are preserved."""
    cleaned, changed = redact_sensitive_text(raw)
    assert changed is expect_redacted and cleaned == expected
    if expect_redacted:
        assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned


def test_escaped_single_quote_secret_stays_redacted() -> None:
    """Rule 5: escaped single-quote key/value secrets remain fully redacted."""
    raw = r"\'password\': \'alpha beta\'"
    cleaned, changed = redact_sensitive_text(raw)
    assert changed is True and REDACTED_MARKER in cleaned
    assert "alpha" not in cleaned and "beta" not in cleaned


@pytest.mark.parametrize(
    ("label", "payload", "expect_redacted"),
    [
        ("plain_a", "a" * 50_000, False),
        ("dot_a", ".a" * 25_000, False),
        ("spaces", " " * 50_000, False),
        ("key_spaces", "key" + " " * 50_000, False),
        ("key_repeat", "key " * 15_000, False),
        ("bearer_spaces", "Bearer" + " " * 50_000, False),
        ("bearer_repeat", "Bearer " * 15_000, True),
        ("https_long", "https://" + "a" * 50_000, False),
        ("pw_unclosed", 'password="' + "a" * 50_000, True),
        ("pw_escaped_bs", 'password=\\"' + "\\" * 50_000, True),
        ("url_repeat", "x://y" * 10_000, False),
        ("digits_scheme", "0" * 50_000 + "://a:b@c", False),
        ("jwt_hyphen", "eyJ-" * 20_000, False),
        ("jwt_dots", "eyJaaaa." * 10_000, True),
        ("jwt_short_hdr", "eyJaaa." * 10_000, False),
        ("jwt_short_pay", "eyJaaaa.aaa." * 10_000, False),
        ("rate_spaces", "rate" + " " * 50_000, False),
    ],
)
def test_adversarial_redos_linear_time_bounds(label: str, payload: str, expect_redacted: bool) -> None:
    """CWE-1333: all redaction rules and rate-limit classifier finish in <0.5s on 50k-char inputs."""
    t0 = time.perf_counter()
    cleaned, redacted = redact_sensitive_text(payload)
    elapsed_redact = time.perf_counter() - t0
    assert elapsed_redact < 0.5, f"{label} redact took {elapsed_redact:.3f}s"
    assert redacted is expect_redacted
    if not expect_redacted:
        assert cleaned == payload

    t1 = time.perf_counter()
    _ = classify_error_and_rate_limit(502, payload)
    elapsed_classify = time.perf_counter() - t1
    assert elapsed_classify < 0.5, f"{label} classify took {elapsed_classify:.3f}s"
