from __future__ import annotations

import ast
import copy
import logging
from pathlib import Path
from typing import Any

import pytest

import core.stdio_resident.turn_error_sse as turn_error_sse
from core.error_code_v2 import (
    ERROR_CODE_RE,
    FLAG_ERROR_CODE_V2,
    event_code,
    get_metrics,
    reject_code,
    rewrite_error_payload,
    v2_code_for,
)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "off")
    get_metrics().reset()
    yield
    get_metrics().reset()


def test_ver_008_regex_and_fullmatch_only() -> None:
    path = Path(__file__).resolve().parents[1] / "core" / "error_code_v2.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    pattern = None
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "ERROR_CODE_RE"
        ):
            call = node.value
            assert isinstance(call, ast.Call)
            argument = call.args[0]
            assert isinstance(argument, ast.Constant)
            pattern = argument.value
    assert isinstance(pattern, str)
    assert pattern.startswith(r"\A")
    assert pattern.endswith(r"\Z")
    assert "$" not in pattern
    calls = [
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]
    assert "match" not in calls
    assert "search" not in calls
    assert "fullmatch" in calls


@pytest.mark.parametrize(
    "kind",
    [
        "upstream_timeout\n", "a\r\nb", "a\rb", "foo\x00bar", "foo\x00",
        "bad code", "ошибка", "١٢٣", "", "ab", "a" * 50,
        None, True, {"bad": 1},
    ],
)
@pytest.mark.parametrize(
    ("status", "expected"),
    [(500, "internal_error"), (400, "invalid_request")],
)
def test_negative_inputs_return_valid_fallback(
    status: int, expected: str, kind: object
) -> None:
    result = v2_code_for(status, kind)
    assert result == expected
    assert ERROR_CODE_RE.fullmatch(result)


def test_legacy_kind_normalization() -> None:
    assert v2_code_for(502, "QUOTA") == "quota_exhausted"
    assert v2_code_for(410, "GAP_DETECTED") == "stream_gap_error"
    assert v2_code_for(400, "contract_violation") == "contract_violation"
    assert v2_code_for(400, "Rate-Limit") == "rate_limit_exceeded"


def test_integer_kind_uses_kind_then_status() -> None:
    assert v2_code_for(500, 401) == "invalid_api_key"
    assert v2_code_for(503, 999) == "server_overloaded"
    assert v2_code_for(500, 999) == "internal_error"


def test_rewrite_status_below_400_is_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "enforce")
    payload = {"error": {"code": "QUOTA"}}
    original = copy.deepcopy(payload)
    assert rewrite_error_payload(200, payload) is payload
    assert payload == original


def test_rewrite_off_is_identity_without_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "off")
    payload = {"error": {"code": "BAD\r\n\x00CODE"}}
    assert rewrite_error_payload(500, payload) is payload
    assert payload["error"]["code"] == "BAD\r\n\x00CODE"
    assert get_metrics().snapshot() == {
        "rejected_total": 0, "divergence_total": 0
    }


def test_rewrite_shadow_preserves_payload_and_sanitizes_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "shadow")
    caplog.set_level(logging.INFO, logger="core.error_code_v2")
    payload = {"error": {"code": "BAD\r\n\x00CODE"}, "request_id": "r1"}
    original = copy.deepcopy(payload)
    assert rewrite_error_payload(500, payload) is payload
    assert payload == original
    assert get_metrics().snapshot() == {
        "rejected_total": 1, "divergence_total": 1
    }
    messages = [
        record.getMessage()
        for record in caplog.records
        if "error_code_divergence" in record.getMessage()
    ]
    assert len(messages) == 1
    assert all(char not in messages[0] for char in "\r\n\x00")
    assert "v2=internal_error" in messages[0]


def test_rewrite_enforce_rewrites_without_mutating_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "enforce")
    payload = {
        "error": {"code": 400, "type": "contract_violation", "message": "bad"},
        "request_id": "r1",
    }
    result = rewrite_error_payload(400, payload)
    assert result is not payload
    assert result["error"]["code"] == "contract_violation"
    assert result["error"]["message"] == "bad"
    assert result["request_id"] == "r1"
    assert payload["error"]["code"] == 400
    assert ERROR_CODE_RE.fullmatch(result["error"]["code"])


def test_reject_and_event_facades(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "off")
    assert reject_code(410, "GAP_DETECTED", "gap_detected") == "gap_detected"
    assert event_code(410, "GAP_DETECTED") == "GAP_DETECTED"
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "shadow")
    assert reject_code(410, "GAP_DETECTED", "gap_detected") == "gap_detected"
    assert event_code(410, "GAP_DETECTED") == "GAP_DETECTED"
    assert get_metrics().snapshot()["divergence_total"] == 2
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "enforce")
    assert reject_code(410, "GAP_DETECTED", "gap_detected") == "stream_gap_error"
    assert event_code(410, "GAP_DETECTED") == "stream_gap_error"


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("off", "BAD\r\nCODE"), ("enforce", "internal_error")],
)
def test_build_turn_error_integration(
    monkeypatch: pytest.MonkeyPatch, mode: str, expected: str
) -> None:
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, mode)
    monkeypatch.setattr(
        turn_error_sse,
        "classify_turn_error",
        lambda error: (500, "upstream_error", "BAD\r\nCODE"),
    )
    resp = turn_error_sse.build_turn_error(RuntimeError("boom"), max_chars=200)
    assert resp.body["error"]["code"] == expected
    if mode == "enforce":
        assert ERROR_CODE_RE.fullmatch(resp.body["error"]["code"])


def test_whitespace_type_falls_back_to_numeric_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "enforce")
    res = rewrite_error_payload(401, {"error": {"code": 401, "type": "   "}})
    assert res["error"]["code"] == "invalid_api_key"
    assert get_metrics().snapshot()["rejected_total"] == 0


def test_misc_edge_cases_and_sanitization(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.error_code_v2 import sanitize_log_token

    assert sanitize_log_token("") == "<invalid>"
    assert v2_code_for(500, "custom_valid_code") == "custom_valid_code"
    assert v2_code_for(404, None) == "model_not_found"
    monkeypatch.setenv(FLAG_ERROR_CODE_V2, "enforce")
    raw = {"not_error": 1}
    assert rewrite_error_payload(500, raw) is raw
