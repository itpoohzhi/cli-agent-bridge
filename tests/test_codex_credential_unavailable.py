"""REQ-P3-002: Codex 401 / revoked OAuth -> 503 credential_unavailable in both classifiers."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.codex_zero_canon_policy as pol  # noqa: E402
from core.stdio_resident import turn_error_sse as tes  # noqa: E402

CRED = "credential_unavailable"
DUMMY_KEY = "sk-dummy-test-000"
DUMMY_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.sig1234567890"

POSITIVE = (
    "HTTP 401 Unauthorized",
    "status code 401",
    "status_code=401",
    "status: 401",
    "401 Unauthorized",
    "Token has been revoked",
    "OAuth token revoked",
    "revoked OAuth credential",
    "token_revoked",
    "invalid_grant",
    "No available accounts",
    "credential_unavailable",
    "Your refresh token was revoked",
    "auth_refresh_exhausted",
    "Please sign in again",
)
NEGATIVE = (
    "processed 401 items",
    "request id 4010 failed",
    "build 1401 unauthorized-looking name",
    "token refreshed successfully",
    "oauth login page rendered",
    "feature flag revoked",
    "ordinary upstream failure",
)


@pytest.mark.parametrize("text", POSITIVE)
def test_auth_markers_map_to_503_in_both_classifiers(text: str) -> None:
    got = pol.classify_error(text)
    assert (got.error_class, got.http_status) == (CRED, 503)
    assert tes.classify_turn_error(RuntimeError(text)) == (503, "service_unavailable", CRED)


@pytest.mark.parametrize("text", NEGATIVE)
def test_non_auth_text_stays_502_in_both_classifiers(text: str) -> None:
    got = pol.classify_error(text)
    assert got.error_class != CRED and got.http_status == 502
    status, _etype, code = tes.classify_turn_error(RuntimeError(text))
    assert status == 502 and code != CRED


def test_explicit_status_401_maps_to_credential_unavailable() -> None:
    got = pol.classify_error("", status_code=401)
    assert (got.error_class, got.http_status) == (CRED, 503)
    assert pol.ERROR_TAXONOMY[CRED][0] == 503


def test_other_statuses_are_not_credential_unavailable() -> None:
    for status in (400, 403, 404, 500):
        assert pol.classify_error("unrelated failure", status_code=status).error_class != CRED


def test_marker_parity_between_classifiers() -> None:
    assert tes.credential_unavailable_text is pol.credential_unavailable_text
    for marker in pol.CREDENTIAL_UNAVAILABLE_MARKERS:
        assert marker == marker.lower()
        assert pol.classify_error(marker).error_class == CRED
        assert tes.classify_turn_error(RuntimeError(marker))[2] == CRED
    for text in (*POSITIVE, *NEGATIVE):
        in_policy = pol.classify_error(text).error_class == CRED
        in_sse = tes.classify_turn_error(RuntimeError(text))[2] == CRED
        assert in_policy == in_sse, text


def test_secrets_redacted_in_401_error_frame() -> None:
    raw = f"HTTP 401 Unauthorized Bearer {DUMMY_KEY} apiKey={DUMMY_KEY} jwt={DUMMY_JWT}"
    resp = tes.build_turn_error(RuntimeError(raw), live_sent=0)
    assert resp.status == 503 and resp.error_type == "service_unavailable"
    assert DUMMY_KEY not in resp.sse and DUMMY_JWT not in resp.sse
    assert DUMMY_KEY not in resp.message and DUMMY_JWT not in resp.message


def test_single_literal_503_credential_return_in_turn_error_sse() -> None:
    """VER-012: the literal appears exactly once (grep -cF counts lines)."""
    literal = 'return 503, "service_unavailable", "credential_unavailable"'
    src = (ROOT / "core" / "stdio_resident" / "turn_error_sse.py").read_text(encoding="utf-8")
    assert sum(1 for line in src.splitlines() if literal in line) == 1
