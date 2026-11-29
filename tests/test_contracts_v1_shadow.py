"""Tests for unified stdlib V1 DTO contracts and observe-only shadow validator."""

from __future__ import annotations

import json
import sys
from dataclasses import fields
from pathlib import Path
from typing import Any, get_type_hints

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.contract_shadow import (  # noqa: E402
    FLAG_CONTRACT_ENFORCE,
    FLAG_CONTRACT_SHADOW,
    ContractViolationError,
    ValidationMode,
    current_validation_mode,
    observe_chat_request,
    observe_receipt,
    observe_turn_envelope,
    observe_turn_result,
    reset_shadow_metrics,
    shadow_metrics_snapshot,
)
from core.contracts_v1 import (  # noqa: E402
    ChatCompletionRequest,
    FinishReason,
    PromptPayload,
    ReceiptEnvelope,
    ReceiptStatus,
    SlidingWindowPolicy,
    ToolCall,
    ToolFunction,
    TurnEnvelope,
    TurnResultV1,
    Usage,
)


@pytest.fixture(autouse=True)
def _isolated_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dyn.json"))
    monkeypatch.delenv(FLAG_CONTRACT_SHADOW, raising=False)
    monkeypatch.delenv(FLAG_CONTRACT_ENFORCE, raising=False)
    reset_shadow_metrics()


def _valid_payload() -> dict[str, Any]:
    return {
        "model": "claude-sonnet-5-5",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
        "reasoning_effort": "high",
        "stream_options": {"include_usage": True},
        "extra_body": {"custom_flag": True},
        "x_client_extension": {"nested": [1, 2, 3]},
    }


def test_default_flags_are_off_and_fast_path_reuses_singleton() -> None:
    assert current_validation_mode() is ValidationMode.OFF
    r1 = observe_chat_request({"model": "", "messages": []})
    r2 = observe_chat_request({"model": "", "messages": []})
    assert r1 is r2
    assert r1.ok is True and r1.mode is ValidationMode.OFF and r1.violations == ()
    assert shadow_metrics_snapshot()["checked"] == 0


def test_shadow_mode_observes_violations_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_CONTRACT_SHADOW, "true")
    assert current_validation_mode() is ValidationMode.SHADOW
    report = observe_chat_request({"model": "", "messages": []})
    assert report.ok is False and report.mode is ValidationMode.SHADOW
    codes = {v.code for v in report.violations}
    assert {"model_invalid", "messages_invalid"} <= codes
    snap = shadow_metrics_snapshot()
    assert (
        snap["checked"] == 1 and snap["failed"] == 1 and snap["enforced_blocked"] == 0
    )


def test_enforce_mode_blocks_invalid_payloads_and_allows_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_CONTRACT_ENFORCE, "true")
    assert current_validation_mode() is ValidationMode.ENFORCE
    ok_report = observe_chat_request(_valid_payload())
    assert ok_report.ok is True and ok_report.mode is ValidationMode.ENFORCE
    with pytest.raises(ContractViolationError) as exc_info:
        observe_chat_request({"model": "gpt-6.1-sol", "messages": [{"role": ""}]})
    assert exc_info.value.report.mode is ValidationMode.ENFORCE
    assert any(
        v.code == "message_role_invalid" for v in exc_info.value.report.violations
    )
    snap = shadow_metrics_snapshot()
    assert (
        snap["checked"] == 2 and snap["passed"] == 1 and snap["enforced_blocked"] == 1
    )


def test_dynamic_config_snapshot_and_fail_closed_corrupt_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "dyn.json"
    cfg.write_text(json.dumps({FLAG_CONTRACT_SHADOW: True}), encoding="utf-8")
    assert current_validation_mode() is ValidationMode.SHADOW
    cfg2 = tmp_path / "broken.json"
    cfg2.write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg2))
    monkeypatch.setenv(FLAG_CONTRACT_ENFORCE, "true")
    assert current_validation_mode() is ValidationMode.OFF


def test_passthrough_extra_bag_preserves_unknown_client_extensions() -> None:
    raw = _valid_payload()
    raw["messages"][0]["cache_control"] = {"type": "ephemeral"}
    req = ChatCompletionRequest.from_mapping(raw, request_id="req-1")
    assert req.model == "claude-sonnet-5-5"
    assert req.request_id == "req-1"
    assert req.passthrough_extra["reasoning_effort"] == "high"
    assert req.passthrough_extra["stream_options"] == {"include_usage": True}
    assert req.passthrough_extra["x_client_extension"] == {"nested": [1, 2, 3]}
    assert req.messages[0].extra["cache_control"] == {"type": "ephemeral"}
    wire = req.to_wire_dict()
    assert wire["reasoning_effort"] == "high"
    assert wire["x_client_extension"] == {"nested": [1, 2, 3]}
    assert wire["messages"][0]["cache_control"] == {"type": "ephemeral"}


def test_p2_lenient_client_fields_do_not_fail_enforce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_CONTRACT_ENFORCE, "true")
    payload = {
        "model": "deepseek-v4.1-flash",
        "messages": [
            {
                "role": "system",
                "content": "be concise",
                "cache_control": {"type": "ephemeral"},
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function"}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": ""},
        ],
        "metadata": {"session": "s-1"},
        "parallel_tool_calls": True,
        "top_p": 0.9,
    }
    report = observe_chat_request(payload)
    assert report.ok is True and report.violations == ()


def test_multimodal_prompt_payload_preserves_text_and_images() -> None:
    blocks = [
        {"type": "text", "text": "describe this screenshot"},
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,AAAA", "detail": "high"},
        },
        {
            "type": "input_image",
            "url": "https://example.local/img.png",
            "mime": "image/png",
            "name": "a.png",
        },
        {"type": "custom_vendor_block", "foo": "bar"},
    ]
    payload = PromptPayload.from_raw(blocks)
    assert payload.text == "describe this screenshot"
    assert payload.has_images is True and payload.is_multimodal is True
    assert len(payload.images) == 2
    assert payload.images[0].url == "data:image/png;base64,AAAA"
    assert payload.images[0].detail == "high"
    assert payload.images[1].name == "a.png"
    assert payload.to_wire_content() == blocks


def test_turn_envelope_has_no_handler_or_any_leaks_and_validates() -> None:
    field_names = {f.name for f in fields(TurnEnvelope)}
    assert "handler" not in field_names
    assert {
        "turn_id",
        "request_id",
        "history_digest",
        "canon_version",
        "subagent_id",
    } <= field_names
    hints = get_type_hints(TurnEnvelope)
    assert all(hint is not Any for hint in hints.values())

    env = TurnEnvelope(
        turn_id="turn-1",
        request_id="req-1",
        model="claude-sonnet-5-5",
        prompt=PromptPayload.from_raw("hi"),
        history_digest="a" * 64,
        canon_version="v1",
        subagent_id="sub-1",
        sliding_window=SlidingWindowPolicy(idle_timeout_s=60.0, safety_cap_s=600.0),
    )
    assert observe_turn_envelope(env, mode=ValidationMode.ENFORCE).ok is True

    bad_env = TurnEnvelope(
        turn_id="",
        request_id="req-1",
        model="claude-sonnet-5-5",
        prompt=PromptPayload(),
        history_digest="",
        canon_version="",
        sliding_window=SlidingWindowPolicy(idle_timeout_s=100.0, safety_cap_s=10.0),
    )
    report = observe_turn_envelope(bad_env, mode=ValidationMode.SHADOW)
    codes = {v.code for v in report.violations}
    assert {"turn_id_empty", "canon_version_empty", "safety_cap_below_idle"} <= codes


def test_turn_result_v1_and_receipt_envelope_validation() -> None:
    call = ToolCall(
        index=0, id="call_1", function=ToolFunction(name="read", arguments="{}")
    )
    result = TurnResultV1(
        turn_id="turn-1",
        request_id="req-1",
        content="done",
        tool_calls=(call,),
        finish_reason=FinishReason.TOOL_CALLS,
        usage=Usage(input_tokens=10, output_tokens=5),
    )
    assert observe_turn_result(result, mode=ValidationMode.ENFORCE).ok is True

    receipt = ReceiptEnvelope(
        receipt_id="rcpt-1",
        request_id="req-1",
        turn_id="turn-1",
        canon_version="v1",
        history_digest="b" * 64,
        status=ReceiptStatus.OK,
        input_bytes=120,
        delivered_bytes=120,
        dropped_bytes=0,
        http_status=200,
    )
    assert observe_receipt(receipt, mode=ValidationMode.ENFORCE).ok is True

    bad_receipt = ReceiptEnvelope(
        receipt_id="",
        request_id="req-1",
        turn_id="turn-1",
        canon_version="v1",
        history_digest="b" * 64,
        dropped_bytes=-1,
        http_status=999,
    )
    with pytest.raises(ContractViolationError) as exc_info:
        observe_receipt(bad_receipt, mode=ValidationMode.ENFORCE)
    codes = {v.code for v in exc_info.value.report.violations}
    assert {
        "receipt_id_empty",
        "receipt_bytes_negative",
        "http_status_invalid",
    } <= codes
