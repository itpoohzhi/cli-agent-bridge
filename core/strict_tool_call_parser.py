"""Strict parsing of complete tool-call steps for recovery (AD-005, INV-S3)."""
from __future__ import annotations

import json
import re
from typing import cast

from core.tool_contract_v2 import (
    ToolContractResult,
    ToolContractV2Config,
    is_tool_contract_v2_enabled,
    parse_tool_calls_v2,
)
from core.transport_failure_contracts import ParsedToolCall

_BLOCK = re.compile(r"<tool_call>(.*?)</tool_call>", re.DOTALL)
_ONLY_BLOCKS = re.compile(r"\s*(?:<tool_call>.*?</tool_call>\s*)+", re.DOTALL)


def _arguments_json(raw: object) -> str | None:
    value = raw
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    if not isinstance(value, dict):
        return None
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _parse_block(body: str) -> ParsedToolCall | None:
    try:
        raw: object = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    obj = cast(dict[str, object], raw)
    name, args = obj.get("name"), _arguments_json(obj.get("arguments", {}))
    if not isinstance(name, str) or not name.strip() or args is None:
        return None
    call_id = obj.get("id")
    return ParsedToolCall(call_id if isinstance(call_id, str) else "", name.strip(), args)


def _legacy_parse_all(text: str) -> tuple[ParsedToolCall, ...] | None:
    if not _ONLY_BLOCKS.fullmatch(text):
        return None
    calls: list[ParsedToolCall] = []
    for match in _BLOCK.finditer(text):
        call = _parse_block(match[1])
        if call is None:
            return None
        calls.append(call)
    return tuple(calls) or None


class StrictToolCallParser:
    def __init__(self, config: ToolContractV2Config | None = None) -> None:
        self._config = config

    def parse_all(self, text: str) -> tuple[ParsedToolCall, ...] | None:
        if not isinstance(text, str):
            return None
        if not is_tool_contract_v2_enabled():
            return _legacy_parse_all(text)
        result = self.parse_v2(text)
        return result.calls if result.tool_dispatch_allowed else None

    def parse_v2(self, text: str | bytes) -> ToolContractResult:
        return parse_tool_calls_v2(text, self._config)


def calls_to_markup(calls: tuple[ParsedToolCall, ...]) -> str:
    blocks: list[str] = []
    for call in calls:
        obj: dict[str, object] = {"name": call.name, "arguments": json.loads(call.arguments_json)}
        if call.call_id:
            obj["id"] = call.call_id
        body = json.dumps(obj, ensure_ascii=False)
        blocks.append(f"<tool_call>{body}</tool_call>")
    return "".join(blocks)
