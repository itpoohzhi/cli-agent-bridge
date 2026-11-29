from __future__ import annotations

from core.log_redaction import SYSTEM_REASON_CODES, redact_log_text


def test_resident_reason_codes_are_preserved() -> None:
    text = "http resident_precommit_refusal status=502 code=resident_dispatch_failed"
    result = redact_log_text(text)

    assert "resident_precommit_refusal" in result
    assert "resident_dispatch_failed" in result
    assert "***" not in result


def test_resident_reason_codes_are_system_codes() -> None:
    assert "resident_precommit_refusal" in SYSTEM_REASON_CODES
    assert "resident_dispatch_failed" in SYSTEM_REASON_CODES


def test_long_secrets_are_redacted() -> None:
    samples = (
        "Bearer sk-live-secret-token-1234567890abcdef",
        "api_key=supersecretvalue12345678901234",
        "raw_token_abcdef12345678901234567890",
    )

    for sample in samples:
        result = redact_log_text(sample)
        assert "***" in result
        assert sample not in result


def test_resident_code_is_preserved_with_secret() -> None:
    secret = "api_key=supersecretvalue12345678901234"
    result = redact_log_text(f"resident_precommit_refusal {secret}")

    assert "resident_precommit_refusal" in result
    assert "***" in result
    assert secret not in result
