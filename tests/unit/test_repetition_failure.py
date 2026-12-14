"""Repetition failures carry redacted receipts instead of successful completions."""

import json

import pytest

from core.repetition_failure import build_repetition_error


@pytest.mark.parametrize("delivered_bytes", [0, 123])
def test_repetition_error_receipt(delivered_bytes: int) -> None:
    payload = build_repetition_error(prompt="private запрос", delivered_bytes=delivered_bytes)
    error = payload["error"]
    assert isinstance(error, dict)
    assert error["code"] == "repetition_loop_detected"
    receipt = error["x_bridge_loss"]
    assert isinstance(receipt, dict)
    assert receipt == {
        "schema": "x_bridge_loss/v2",
        "reason": "repetition_loop_detected",
        "http_status": 502,
        "prompt_bytes": len("private запрос".encode("utf-8")),
        "delivered_bytes": delivered_bytes,
        "chunk_count": 0,
        "chunk_index": 0,
        "digest_mode": "omitted",
        "prompt_digest": "",
        "truncated": True,
    }
    assert "private" not in json.dumps(payload)
    assert "choices" not in payload
