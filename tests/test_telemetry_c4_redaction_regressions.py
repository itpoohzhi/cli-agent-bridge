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
    "raw",
    [
        "https://example.org:8080/path",
        "https://user@example.org/path",
        "https://user@example.org:8080/path",
        "https://user:@example.org/path",
        "https://:pass@example.org/path",
        "123://u:p@h",
        "...://u:p@h",
    ],
)
def test_f001_non_credential_urls_remain_unchanged(raw: str) -> None:
    """F-001: URLs without a valid scheme or non-empty user:pass@ are not falsely redacted."""
    cleaned, changed = redact_sensitive_text(raw)
    assert changed is False and cleaned == raw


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
        ("jwt_hyphen", "eyJ-" * 12_500, False),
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
