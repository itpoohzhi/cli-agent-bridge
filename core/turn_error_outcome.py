"""Классификация форматных ошибок хода по структурным признакам."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from core.agy_v2_wire import map_v2_turn_error_outcome as classify_v2_outcome_error

__all__ = (
    "NEUTRAL_FORMAT_ERROR_KINDS",
    "PASSTHROUGH_FORMAT_ERROR_CODES",
    "classify_neutral_format_error",
    "classify_passthrough_format_error",
    "classify_v2_outcome_error",
    "format_discard_reason",
)

NEUTRAL_FORMAT_ERROR_KINDS: Final[frozenset[str]] = frozenset({
    "malformed_tool_call",
    "unclosed_tool_call",
    "unauthorized_tool_call",
})
PASSTHROUGH_FORMAT_ERROR_CODES: Final[Mapping[str, str]] = MappingProxyType({
    "tool_call_parse_error": "malformed_tool_call",
    "upstream_tool_mode_violation": "unauthorized_tool_call",
})


def classify_neutral_format_error(error_kind: str | None) -> str | None:
    if isinstance(error_kind, str) and error_kind in NEUTRAL_FORMAT_ERROR_KINDS:
        return error_kind
    return None


def classify_passthrough_format_error(error_code: str | None) -> str | None:
    return PASSTHROUGH_FORMAT_ERROR_CODES.get(error_code) if isinstance(error_code, str) else None


def format_discard_reason(error_kind: str | None, error_code: str | None = None) -> str | None:
    return classify_neutral_format_error(error_kind) or classify_passthrough_format_error(error_code)
