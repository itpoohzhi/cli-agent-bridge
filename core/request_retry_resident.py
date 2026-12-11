"""Resident terminal classification before committing persistent history."""
from __future__ import annotations

from collections.abc import Mapping

from core.stdio_resident.runtime_types import ResidentStreamError
from core.v2_attempt import BridgeResult, classify_turn_result


def check_empty_terminal(context: Mapping[str, object] | None, has_semantics: bool) -> None:
    if not context or context.get("_retry_empty_result_detection_enabled") is not True:
        return
    result = classify_turn_result(has_text=has_semantics, has_reasoning=False, has_tool_calls=False, has_error=False)
    if result is BridgeResult.EMPTY_RESULT:
        raise ResidentStreamError("empty_result", code="empty_result")
