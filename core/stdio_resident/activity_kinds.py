"""Классификация полезной активности декодированных чанков резидентного хода.

TOOL-ACTIVITY-001: события tool-фазы движка (стриминг аргументов tool_use,
item-кадры app-server) двигают idle/first_progress-окно, не создавая текста.
"""

from __future__ import annotations

from core.stdio_resident.protocol_driver import DecodedChunk
from core.timeout_ladder import ActivityKind


def useful_activity_kind(chunk: DecodedChunk | None, is_term: bool) -> ActivityKind | None:
    """Полезный вид активности: terminal | tool_calls | tool_activity | text | reasoning | progress."""
    if is_term:
        return ActivityKind.CONTENT
    if chunk is None:
        return None
    if getattr(chunk, "tool_calls", None):
        return ActivityKind.TOOL_CALLS
    if getattr(chunk, "tool_activity", False):
        return ActivityKind.TOOL_CALLS
    if getattr(chunk, "text", ""):
        return ActivityKind.CONTENT
    if getattr(chunk, "reasoning", "") or getattr(chunk, "reasoning_text", "") or getattr(chunk, "progress", False):
        return ActivityKind.REASONING
    return None
