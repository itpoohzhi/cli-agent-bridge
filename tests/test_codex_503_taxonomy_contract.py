"""Contract tests for all 5 HTTP 503 error codes in codex_zero_canon_policy (W3)."""
from __future__ import annotations

import pytest

from core.codex_zero_canon_policy import ERROR_TAXONOMY, classify_error


@pytest.mark.parametrize(
    "msg,expected",
    [
        ("server_overloaded: Selected model is at capacity", "server_overloaded"),
        ("credential_unavailable: no available accounts", "credential_unavailable"),
        ("slot_lease_timeout waiting for codex slot", "slot_lease_timeout"),
        ("all_routes_open circuit breaker", "all_routes_open"),
        ("bridge_draining in progress", "bridge_draining"),
    ],
)
def test_http_503_taxonomy_preserves_all_five_codes(msg: str, expected: str) -> None:
    cls = classify_error(msg, status_code=503)
    assert cls.error_class == expected
    assert cls.http_status == 503
    assert ERROR_TAXONOMY[expected][0] == 503
