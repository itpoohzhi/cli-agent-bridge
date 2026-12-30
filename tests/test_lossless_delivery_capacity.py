"""L1 tests for pure lossless delivery capacity SSOT & preflight (T-ISO-I3/I4)."""

from __future__ import annotations

import json
from typing import Final

import pytest

from core.context_overflow_wire import OVERFLOW_ERROR_CODE, OVERFLOW_HTTP_STATUS
from core.lossless_chunker import encode_user_ndjson_frame
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES, LosslessLimits
from core.lossless_delivery_capacity import (
    FLAG_CAPACITY_SSOT,
    REASON_MAX_CHUNKS_EXCEEDED,
    evaluate_delivery_capacity,
    is_delivery_capacity_ssot_enabled,
    resolve_limit_source,
)
from core.resident_identity import ResidentRequestError

_SECRET_MARKER: Final[str] = "TOP_SECRET_PROMPT_CANARY_987654321"
_SIZE_17_CHUNKS: Final[int] = 1_470_156
_SIZE_39_CHUNKS: Final[int] = 3_468_101


def _sized_prompt(total_bytes: int) -> str:
    body_len = total_bytes - len(_SECRET_MARKER)
    assert body_len >= 0
    prompt = _SECRET_MARKER + ("a" * body_len)
    assert len(prompt.encode("utf-8")) == total_bytes
    return prompt


def _clamped_encoder(text: str) -> bytes:
    encoded = encode_user_ndjson_frame(text)
    if len(encoded) > HARD_FRAME_CLAMP_BYTES:
        raise ResidentRequestError(
            http_status=OVERFLOW_HTTP_STATUS,
            code=OVERFLOW_ERROR_CODE,
            message="frame exceeds HARD_FRAME_CLAMP_BYTES",
        )
    return encoded


@pytest.mark.parametrize(
    ("max_chunks", "expect_allowed", "expect_status", "expect_chunks"),
    [
        (16, False, 413, 0),
        (32, True, None, 17),
        (64, True, None, 17),
    ],
)
def test_capacity_1470156_bytes_requires_17_chunks(
    max_chunks: int,
    expect_allowed: bool,
    expect_status: int | None,
    expect_chunks: int,
) -> None:
    prompt = _sized_prompt(_SIZE_17_CHUNKS)
    limits = LosslessLimits(max_chunks=max_chunks)
    decision = evaluate_delivery_capacity(
        prompt,
        single_frame_encoder=_clamped_encoder,
        limits=limits,
        limit_source="file",
    )
    assert decision.allowed is expect_allowed
    assert decision.http_status == expect_status
    assert decision.chunk_count == expect_chunks
    assert decision.required_chunks_at_least == 17
    assert decision.prompt_bytes == _SIZE_17_CHUNKS
    assert decision.max_chunks == max_chunks
    assert decision.safe_frame_bytes == limits.safe_frame_bytes
    assert decision.hard_frame_clamp_bytes == limits.hard_frame_clamp_bytes
    assert decision.limit_source == "file"
    assert decision.truncated is False
    expected_reason = "" if expect_allowed else REASON_MAX_CHUNKS_EXCEEDED
    assert decision.reason == expected_reason


@pytest.mark.parametrize(
    ("max_chunks", "expect_allowed", "expect_status", "expect_chunks"),
    [
        (16, False, 413, 0),
        (32, False, 413, 0),
        (64, True, None, 39),
    ],
)
def test_capacity_3468101_bytes_requires_39_chunks(
    max_chunks: int,
    expect_allowed: bool,
    expect_status: int | None,
    expect_chunks: int,
) -> None:
    prompt = _sized_prompt(_SIZE_39_CHUNKS)
    limits = LosslessLimits(max_chunks=max_chunks)
    decision = evaluate_delivery_capacity(
        prompt,
        single_frame_encoder=_clamped_encoder,
        limits=limits,
        limit_source="env",
    )
    assert decision.allowed is expect_allowed
    assert decision.http_status == expect_status
    assert decision.chunk_count == expect_chunks
    assert decision.required_chunks_at_least == 39
    assert decision.prompt_bytes == _SIZE_39_CHUNKS
    assert decision.max_chunks == max_chunks
    assert decision.limit_source == "env"
    assert decision.truncated is False
    expected_reason = "" if expect_allowed else REASON_MAX_CHUNKS_EXCEEDED
    assert decision.reason == expected_reason


def test_error_payload_is_structured_and_redacts_raw_prompt() -> None:
    prompt = _sized_prompt(_SIZE_17_CHUNKS)
    decision = evaluate_delivery_capacity(
        prompt,
        single_frame_encoder=_clamped_encoder,
        limits=LosslessLimits(max_chunks=16),
        limit_source="default",
    )
    assert decision.allowed is False
    assert decision.truncated is False
    payload = decision.to_error_payload()
    assert payload["code"] == OVERFLOW_ERROR_CODE
    assert payload["http_status"] == 413
    assert payload["reason"] == REASON_MAX_CHUNKS_EXCEEDED
    assert payload["truncated"] is False
    assert payload["chunk_count"] == 0
    assert payload["required_chunks_at_least"] == 17
    assert payload["max_chunks"] == 16
    assert payload["prompt_bytes"] == _SIZE_17_CHUNKS
    assert payload["limit_source"] == "default"
    serialized = json.dumps(payload, sort_keys=True)
    assert _SECRET_MARKER not in serialized
    assert "aaaa" not in serialized


def test_canonical_framer_catches_json_escape_overflow_missed_by_coarse_math() -> None:
    # Raw bytes fit 16 * safe_frame_bytes, but JSON escaping ("\n" -> "\\n")
    # plus framing markers force >16 chunks via build_cold_turn_frames.
    raw_len = 1_400_000
    escapes = 60_000
    prompt = _SECRET_MARKER + ("x" * (raw_len - len(_SECRET_MARKER) - escapes)) + ("\n" * escapes)
    limits = LosslessLimits(max_chunks=16)
    assert len(prompt.encode("utf-8")) < limits.max_chunks * limits.safe_frame_bytes
    decision = evaluate_delivery_capacity(
        prompt,
        single_frame_encoder=_clamped_encoder,
        limits=limits,
    )
    assert decision.allowed is False
    assert decision.http_status == 413
    assert decision.required_chunks_at_least == 17
    assert decision.truncated is False
    assert decision.reason == REASON_MAX_CHUNKS_EXCEEDED


def test_small_prompt_uses_single_frame_without_chunking() -> None:
    prompt = f"{_SECRET_MARKER}: hello"
    decision = evaluate_delivery_capacity(
        prompt,
        single_frame_encoder=_clamped_encoder,
        limits=LosslessLimits(max_chunks=16),
    )
    assert decision.allowed is True
    assert decision.http_status is None
    assert decision.chunk_count == 1
    assert decision.required_chunks_at_least == 1
    assert decision.prompt_bytes == len(prompt.encode("utf-8"))
    assert decision.truncated is False
    assert decision.reason == ""


def test_kill_switch_defaults_false_and_respects_truthy_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(FLAG_CAPACITY_SSOT, raising=False)
    assert is_delivery_capacity_ssot_enabled() is False
    assert is_delivery_capacity_ssot_enabled({}) is False
    for falsy in ("", " ", "0", "false", "FALSE", "no", "off", "invalid"):
        assert is_delivery_capacity_ssot_enabled({FLAG_CAPACITY_SSOT: falsy}) is False
    for truthy in ("1", "true", "TRUE", " yes ", "On"):
        assert is_delivery_capacity_ssot_enabled({FLAG_CAPACITY_SSOT: truthy}) is True


@pytest.mark.parametrize(
    ("env", "dynamic_cfg", "expected"),
    [
        ({}, None, ("default", False)),
        ({"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "  "}, {}, ("default", False)),
        ({}, {"lossless_max_chunks": None}, ("default", False)),
        ({}, {"lossless_max_chunks": ""}, ("default", False)),
        ({}, {"lossless_max_chunks": 32}, ("file", False)),
        ({"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "32"}, None, ("env", False)),
        ({"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "32"}, {}, ("env", False)),
        (
            {"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "32"},
            {"lossless_max_chunks": 64},
            ("env", True),
        ),
        (
            {"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "32"},
            {"lossless_max_chunks": "32"},
            ("env", True),
        ),
    ],
)
def test_resolve_limit_source_priority_and_shadowing(
    env: dict[str, str],
    dynamic_cfg: dict[str, object] | None,
    expected: tuple[str, bool],
) -> None:
    assert resolve_limit_source(env, dynamic_cfg) == expected


def test_resolve_limit_source_supports_custom_keys() -> None:
    assert (
        resolve_limit_source(
            {"CUSTOM_ENV": "64"},
            {"custom_dyn": 32},
            env_key="CUSTOM_ENV",
            dyn_key="custom_dyn",
        )
        == ("env", True)
    )
    assert (
        resolve_limit_source(
            {},
            {"custom_dyn": 32},
            env_key="CUSTOM_ENV",
            dyn_key="custom_dyn",
        )
        == ("file", False)
    )


def test_lossless_disabled_overflow_returns_413_and_other_errors_propagate() -> None:
    prompt = _sized_prompt(120_000)
    decision = evaluate_delivery_capacity(
        prompt,
        single_frame_encoder=_clamped_encoder,
        limits=LosslessLimits(lossless_enabled=False, max_chunks=16),
    )
    assert decision.allowed is False
    assert decision.http_status == 413
    assert decision.truncated is False

    def _bad_encoder(text: str) -> bytes:
        del text
        raise ResidentRequestError(http_status=400, code="bad_request", message="bad")

    with pytest.raises(ResidentRequestError) as caught:
        _ = evaluate_delivery_capacity(
            "small",
            single_frame_encoder=_bad_encoder,
            limits=LosslessLimits(lossless_enabled=False),
        )
    assert caught.value.http_status == 400
