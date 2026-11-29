"""OPEN-09 / B-08 tests: OpenAI string error.code taxonomy + DSH/Hermes compatibility."""

from __future__ import annotations

import importlib
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, cast

import pytest


class _JsonSchemaModule(Protocol):
    def validate(self, *, instance: object, schema: Mapping[str, object]) -> None: ...


def _load_jsonschema() -> _JsonSchemaModule | None:
    try:
        mod = importlib.import_module("jsonschema")
    except ImportError:
        return None
    return cast(_JsonSchemaModule, cast(object, mod))


_JSONSCHEMA: _JsonSchemaModule | None = _load_jsonschema()

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.error_taxonomy import (  # noqa: E402
    BridgeErrorCode,
    classify_upstream_error,
    error_response,
    format_openai_error,
    map_bridge_failure_code,
    normalize_error_code,
)

OPENAI_ERROR_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["error"],
    "additionalProperties": False,
    "properties": {
        "error": {
            "type": "object",
            "required": ["message", "type", "param", "code"],
            "additionalProperties": False,
            "properties": {
                "message": {"type": "string", "minLength": 1},
                "type": {"type": "string", "minLength": 1},
                "param": {"type": ["string", "null"]},
                "code": {"type": ["string", "null"]},
            },
        }
    },
}

# Client classifier patterns mirroring DSH (`dsh-stream-retry`) and Hermes (`FailoverReason`).
_HERMES_CONTEXT_OVERFLOW_RE = re.compile(r"context_length_exceeded|prompt_too_large")
_HERMES_RATE_LIMIT_RE = re.compile(r"rate_limit_exceeded|quota_exhausted")
_DSH_RETRYABLE_STREAM_CODES = frozenset(
    {
        "stream_error",
        "upstream_timeout",
        "upstream_unavailable",
        "server_overloaded",
        "rate_limit_exceeded",
    }
)


def _validate_openai_error_payload(payload: Mapping[str, object]) -> None:
    """Validate OpenAI error envelope via stdlib checks and optional jsonschema."""
    assert set(payload.keys()) == {"error"}
    err_obj = payload["error"]
    assert isinstance(err_obj, dict)
    err = cast(dict[str, object], err_obj)
    assert set(err.keys()) == {"message", "type", "param", "code"}
    assert isinstance(err["message"], str)
    assert len(err["message"]) >= 1
    assert isinstance(err["type"], str)
    assert len(err["type"]) >= 1
    assert isinstance(err["param"], str | None)
    assert isinstance(err["code"], str | None)
    if _JSONSCHEMA is not None:
        _JSONSCHEMA.validate(instance=payload, schema=OPENAI_ERROR_SCHEMA)


def test_all_bridge_error_codes_are_canonical_lowercase_strings() -> None:
    for member in BridgeErrorCode:
        assert isinstance(member.value, str)
        assert re.fullmatch(r"[a-z][a-z0-9_]{2,48}", member.value), member


@pytest.mark.parametrize(
    ("status", "raw_code", "expected_code"),
    [
        (400, BridgeErrorCode.CONTEXT_LENGTH_EXCEEDED, "context_length_exceeded"),
        (400, None, None),
        (400, "", None),
        (429, 429, "rate_limit_exceeded"),
        (429, "QUOTA", "quota_exhausted"),
        (502, 502, "upstream_unavailable"),
        (502, "502", "upstream_unavailable"),
        (503, 503, "server_overloaded"),
        (504, 504, "upstream_timeout"),
        (413, 413, "prompt_too_large"),
        (410, 410, "stream_gap_error"),
        (500, 599, "internal_error"),
        (400, "custom_vendor_code", "custom_vendor_code"),
    ],
)
def test_normalize_and_format_openai_error_enforces_string_or_null_code(
    status: int, raw_code: str | int | BridgeErrorCode | None, expected_code: str | None
) -> None:
    assert normalize_error_code(raw_code, status=status) == expected_code
    out_status, payload = format_openai_error(
        status, raw_code, "upstream failure", "api_error"
    )
    assert out_status == status
    _validate_openai_error_payload(payload)
    err = payload["error"]
    assert isinstance(err, dict)
    assert err["code"] == expected_code
    assert err["code"] is None or isinstance(err["code"], str)
    assert type(err["code"]) is not int


def test_format_openai_error_sanitizes_secrets_and_preserves_param() -> None:
    status, payload = format_openai_error(
        401,
        BridgeErrorCode.AUTHENTICATION_FAILED,
        "Auth failed with sk-secret1234567890 and Bearer topsecret",
        "authentication_error",
        param="authorization",
    )
    assert status == 401
    _validate_openai_error_payload(payload)
    err = payload["error"]
    assert isinstance(err, dict)
    msg = str(err["message"])
    assert "sk-secret1234567890" not in msg and "topsecret" not in msg
    assert err["param"] == "authorization" and err["code"] == "invalid_api_key"


@pytest.mark.parametrize(
    ("reason", "status", "expected"),
    [
        ("context_overflow", 400, BridgeErrorCode.CONTEXT_LENGTH_EXCEEDED),
        ("context_length_exceeded", 400, BridgeErrorCode.CONTEXT_LENGTH_EXCEEDED),
        ("prompt_too_large", 413, BridgeErrorCode.PROMPT_TOO_LARGE),
        ("rate_limit", 429, BridgeErrorCode.RATE_LIMIT_EXCEEDED),
        ("QUOTA", 429, BridgeErrorCode.QUOTA_EXHAUSTED),
        ("timeout", 504, BridgeErrorCode.UPSTREAM_TIMEOUT),
        ("TRANSPORT", 502, BridgeErrorCode.UPSTREAM_UNAVAILABLE),
        ("PI_AI_ERROR", 502, BridgeErrorCode.UPSTREAM_INTERRUPTED),
        ("overloaded_error", 503, BridgeErrorCode.OVERLOADED),
        ("stream_error", 502, BridgeErrorCode.STREAM_ERROR),
        ("unknown_reason", 504, BridgeErrorCode.UPSTREAM_TIMEOUT),
    ],
)
def test_hermes_and_dsh_failure_mapping_compatibility(
    reason: str, status: int, expected: BridgeErrorCode
) -> None:
    mapped = map_bridge_failure_code(reason, status=status)
    assert mapped is expected
    _, payload = format_openai_error(status, mapped, f"failure: {reason}", "api_error")
    _validate_openai_error_payload(payload)
    err = payload["error"]
    assert isinstance(err, dict)
    code = str(err["code"])
    if mapped in {
        BridgeErrorCode.CONTEXT_LENGTH_EXCEEDED,
        BridgeErrorCode.PROMPT_TOO_LARGE,
    }:
        assert _HERMES_CONTEXT_OVERFLOW_RE.search(code)
    if mapped in {BridgeErrorCode.RATE_LIMIT_EXCEEDED, BridgeErrorCode.QUOTA_EXHAUSTED}:
        assert _HERMES_RATE_LIMIT_RE.search(code)
    if mapped in {
        BridgeErrorCode.STREAM_ERROR,
        BridgeErrorCode.UPSTREAM_TIMEOUT,
        BridgeErrorCode.UPSTREAM_UNAVAILABLE,
        BridgeErrorCode.OVERLOADED,
        BridgeErrorCode.RATE_LIMIT_EXCEEDED,
    }:
        assert code in _DSH_RETRYABLE_STREAM_CODES


def test_legacy_classify_upstream_error_preserved() -> None:
    classified = classify_upstream_error("Individual quota reached", status_code=429)
    status, payload, _ = error_response(classified)
    err = payload["error"]
    assert isinstance(err, dict)
    assert status == 429 and err["code"] == "QUOTA"
    norm = normalize_error_code(classified.code, status=status)
    assert norm == "quota_exhausted"
