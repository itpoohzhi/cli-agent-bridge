"""Pure zero-I/O stderr noise filter for benign agy-bridge warnings."""

from __future__ import annotations

import re
from collections.abc import Iterable

_PLAN_NO_EFFECT_RE = re.compile(
    r"warning:\s+--mode plan has no effect while slash command expansion is disabled\."
)


def is_benign_agy_stderr_line(line: str) -> bool:
    """Return True only when line strictly matches a known benign agy stderr warning."""
    return bool(_PLAN_NO_EFFECT_RE.fullmatch((line or "").strip()))


def filter_agy_stderr_lines(lines: Iterable[str]) -> tuple[list[str], int]:
    """Filter benign lines from stderr, returning (kept_lines, dropped_count)."""
    kept: list[str] = []
    dropped = 0
    for line in lines:
        if is_benign_agy_stderr_line(line):
            dropped += 1
        else:
            kept.append(line)
    return kept, dropped
