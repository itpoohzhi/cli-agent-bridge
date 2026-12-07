from __future__ import annotations

import inspect
import json
import re
from typing import get_type_hints

import pytest

from core.lossless_contracts import LossReceipt, build_loss_receipt

CANARY = "SECRET_CANARY_999"
COMPAT_MESSAGE = "Prompt is too long: exceeds the context window"


async def test_receipt_and_builder_declare_boolean_truncated_default() -> None:
    """W0: both public entry points explicitly declare truncated: bool = False."""
    for entry_point in (LossReceipt, build_loss_receipt):
        parameter = inspect.signature(entry_point).parameters["truncated"]
        assert parameter.default is False
        assert get_type_hints(entry_point)["truncated"] is bool


async def test_receipt_default_serializes_false_without_raw_prompt() -> None:
    """W0/THREAT-001: omitted truncated is a JSON boolean, never prompt data."""
    receipt = LossReceipt(
        reason="context_overflow",
        http_status=413,
        prompt_bytes=0,
        delivered_bytes=0,
        chunk_count=0,
        chunk_index=0,
        digest_mode="omitted",
        prompt_digest="",
    )
    assert receipt.truncated is False
    assert receipt.to_wire_dict()["truncated"] is False
    built = build_loss_receipt(reason="context_overflow", http_status=413, prompt_raw=b"")
    assert built.truncated is False
    assert built.to_wire_dict()["truncated"] is False


@pytest.mark.parametrize("truncated", [False, True])
async def test_receipt_constructor_preserves_explicit_truncated(truncated: bool) -> None:
    """W0: direct construction preserves both boolean values on the wire."""
    receipt = LossReceipt(
        reason="context_overflow",
        http_status=413,
        prompt_bytes=0,
        delivered_bytes=0,
        chunk_count=0,
        chunk_index=0,
        digest_mode="omitted",
        prompt_digest="",
        truncated=truncated,
    )
    wire = json.loads(json.dumps(receipt.to_wire_dict()))
    assert receipt.truncated is truncated
    assert wire["truncated"] is truncated
    assert isinstance(wire["truncated"], bool)


@pytest.mark.parametrize("truncated", [False, True])
async def test_receipt_builder_preserves_explicit_truncated(truncated: bool) -> None:
    """W0/THREAT-001: builder forwards truncated without exposing prompt bytes."""
    receipt = build_loss_receipt(
        reason="context_overflow",
        http_status=413,
        prompt_raw=CANARY.encode(),
        truncated=truncated,
    )
    wire = json.loads(json.dumps(receipt.to_wire_dict()))
    assert receipt.truncated is truncated
    assert wire["truncated"] is truncated
    assert isinstance(wire["truncated"], bool)
    assert wire["prompt_bytes"] == len(CANARY.encode())
    assert CANARY not in json.dumps(wire)


@pytest.mark.parametrize("digest_mode", ["omitted", "salted_hmac"])
async def test_context_overflow_wire_contract_and_redaction(digest_mode: str) -> None:
    """W0/THREAT-001: shared builder returns the canonical redacted 413 body."""
    from core.context_overflow_wire import build_context_overflow_wire

    status, body = build_context_overflow_wire(
        detail=f"backend rejected {CANARY}",
        prompt_raw=CANARY.encode(),
        reason="context_overflow",
        digest_mode=digest_mode,
        redact_fn=lambda text: text.replace(CANARY, "[REDACTED]"),
        extra_error_fields={"param": "messages"},
    )
    assert status == 413
    error = body["error"]
    assert isinstance(error, dict)
    assert error["type"] == "invalid_request_error"
    assert error["code"] == "context_length_exceeded"
    msg = error["message"]
    assert isinstance(msg, str)
    assert COMPAT_MESSAGE in msg
    assert error["param"] == "messages"
    receipt = error["x_bridge_loss"]
    assert isinstance(receipt, dict)
    assert receipt["schema"] == "x_bridge_loss/v2"
    assert receipt["truncated"] is False
    assert isinstance(receipt["truncated"], bool)
    assert receipt["http_status"] == 413
    assert receipt["prompt_bytes"] == len(CANARY.encode())
    assert receipt["digest_mode"] == digest_mode
    assert CANARY not in json.dumps(body)


async def test_wire_satisfies_hermes_opencode_dsh_and_layer2_classifiers() -> None:
    """W0: code, message regex and Layer 2 boolean survive JSON transport."""
    from core.context_overflow_wire import build_context_overflow_wire

    status, body = build_context_overflow_wire(
        detail="",
        prompt_raw=b"",
        reason="context_overflow",
        digest_mode="omitted",
        redact_fn=lambda text: text,
        extra_error_fields={},
    )
    error = json.loads(json.dumps(body))["error"]
    assert status == 413
    # Hermes/OpenCode/DSH recognition paths: structured code or message fallback.
    assert error["code"] == "context_length_exceeded"
    assert re.search(r"(?i)prompt is too long|exceeds the context window", error["message"])
    # Layer 2 must distinguish a refusal from actual truncation (including 0/1).
    assert error["x_bridge_loss"]["truncated"] is False
    assert isinstance(error["x_bridge_loss"]["truncated"], bool)
