"""Zero-dependency parsing of the ``X-Bridge-First-Progress-Timeout-S`` header."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

FIRST_PROGRESS_HEADER_NAME = "X-Bridge-First-Progress-Timeout-S"
FIRST_PROGRESS_HARD_CEILING_S = 1200.0
MAX_HEADER_LEN_CHARS = 16

_INVALID_MESSAGE = "invalid X-Bridge-First-Progress-Timeout-S"
_HEADER_NAME_LOWER = FIRST_PROGRESS_HEADER_NAME.lower()
_SECONDS_RE = re.compile(r"[0-9]+(\.[0-9]+)?")

HeaderInput = Mapping[str, str] | Sequence[tuple[str, str]]


class InvalidFirstProgressHeaderError(ValueError):
    """Raised when the header is present but cannot be honoured."""

    def __init__(self, message: str = _INVALID_MESSAGE) -> None:
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class HeaderParseResult:
    """Resolution outcome; ``value_s`` is ``None`` when the header is absent."""

    present: bool
    value_s: float | None


def _collect_raw_values(headers: HeaderInput) -> list[str]:
    """Return every raw value bound to the header name, case-insensitively."""
    if isinstance(headers, Mapping):
        return [
            value
            for name, value in headers.items()
            if name.lower() == _HEADER_NAME_LOWER
        ]
    return [value for name, value in headers if name.lower() == _HEADER_NAME_LOWER]


def _parse_raw_seconds(raw: str) -> float:
    """Parse a raw value into seconds, rejecting any ambiguous syntax."""
    if len(raw) > MAX_HEADER_LEN_CHARS:
        raise InvalidFirstProgressHeaderError()
    if _SECONDS_RE.fullmatch(raw) is None:
        raise InvalidFirstProgressHeaderError()
    value_s = float(raw)
    if not math.isfinite(value_s) or value_s <= 0.0:
        raise InvalidFirstProgressHeaderError()
    return value_s


def _effective_ceiling(resolved_safety_cap_s: float | None) -> float:
    """Return the hard ceiling narrowed by the resolved safety cap."""
    if resolved_safety_cap_s is None:
        return FIRST_PROGRESS_HARD_CEILING_S
    if not math.isfinite(resolved_safety_cap_s) or resolved_safety_cap_s <= 0.0:
        return FIRST_PROGRESS_HARD_CEILING_S
    return min(FIRST_PROGRESS_HARD_CEILING_S, resolved_safety_cap_s)


def parse_first_progress_header(
    headers: HeaderInput,
    *,
    resolved_safety_cap_s: float | None = None,
) -> HeaderParseResult:
    """Resolve the header; duplicates, junk and over-ceiling values raise."""
    raw_values = _collect_raw_values(headers)
    if not raw_values:
        return HeaderParseResult(present=False, value_s=None)
    if len(raw_values) > 1:
        raise InvalidFirstProgressHeaderError()
    value_s = _parse_raw_seconds(raw_values[0])
    if value_s > _effective_ceiling(resolved_safety_cap_s):
        raise InvalidFirstProgressHeaderError()
    return HeaderParseResult(present=True, value_s=value_s)
