"""Regression tests for exact resetsAt + 5s skew without +5400s drift (W2)."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

BRIDGE = Path(__file__).resolve().parents[1] / "bridges" / "claude-p-bridge"
sys.path.insert(0, str(BRIDGE))
from claude_rate_limit import RESETS_AT_SKEW_S, parse_claude_rate_limit, rate_limit_error_body  # noqa: E402


def _event(resets_at: int, rate_limit_type: str = "five_hour") -> dict[str, Any]:
    return {
        "result": {
            "is_error": True,
            "api_error": "usage_limit_reached",
            "api_error_status": 429,
            "api_error_params": {
                "rate_limit_info": {
                    "status": "rejected",
                    "resetsAt": resets_at,
                    "rateLimitType": rate_limit_type,
                }
            },
        }
    }


@pytest.mark.parametrize("resets_at", [1798637400, 1798655400])
def test_provider_resets_at_has_5s_skew_no_5400s_drift(resets_at: int) -> None:
    payload = _event(resets_at)
    info = parse_claude_rate_limit(payload, now_epoch=resets_at - 120)
    assert info is not None
    assert info.resets_at_epoch == resets_at
    assert info.rate_limit_type == "five_hour"
    body = rate_limit_error_body(payload)
    assert body is not None
    assert body["resets_at_epoch"] == resets_at
    assert body["expires_at"] == resets_at + RESETS_AT_SKEW_S
    assert 0 <= body["expires_at"] - body["resets_at_epoch"] <= 5
    assert body["source"] == "provider_resets_at"
    assert body["rate_limit_type"] == "five_hour"
    assert body["code"] == 429
