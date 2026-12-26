"""Адаптер строгого разбора блоков для восстановления шага."""

from __future__ import annotations

import json
from typing import cast

from core.tool_contract_v2 import (
    CLOSE_TAG,
    OPEN_TAG,
    ToolContractResult,
    ToolContractV2Config,
    parse_tool_calls_v2,
    read_tool_contract_v2_config,
)
from core.transport_failure_contracts import ParsedToolCall


class StrictToolCallParser:
    """Порт ToolCallParser для проверки всех вызовов шага."""

    def __init__(self, config: ToolContractV2Config | None = None) -> None:
        self._config = config if config is not None else read_tool_contract_v2_config()

    def parse_v2(self, text: str | bytes) -> ToolContractResult:
        return parse_tool_calls_v2(text, self._config)

    def parse_all(self, text: str) -> tuple[ParsedToolCall, ...] | None:
        if not isinstance(text, str):
            return None
        result = self.parse_v2(text)
        return result.calls if result.tool_dispatch_allowed else None


def calls_to_markup(calls: tuple[ParsedToolCall, ...]) -> str:
    """Каноническая разметка проверенных вызовов для эмулятора."""
    parts = []
    for call in calls:
        body = {"name": call.name, "arguments": cast(object, json.loads(call.arguments_json))}
        if call.call_id:
            body["id"] = call.call_id
        parts.append(OPEN_TAG + json.dumps(body, ensure_ascii=False) + CLOSE_TAG)
    return "".join(parts)
