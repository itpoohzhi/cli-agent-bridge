"""Item-уведомления codex app-server как живой прогресс tool-фазы (TOOL-ACTIVITY-001)."""

from __future__ import annotations

from collections.abc import Mapping

from core.stdio_resident.config import resident_tool_activity_enabled
from core.stdio_resident.protocol_driver import DecodedChunk


def item_activity_chunk(payload: Mapping[str, object]) -> DecodedChunk | None:
    """Чанк-активность для item-кадра хода (старт/завершение команды или вызова).

    Kill-switch `BRIDGE_RESIDENT_TOOL_ACTIVITY_ENABLED` (дефолт True) возвращает None —
    прежний обрыв молчаливой tool-фазы по idle_timeout.
    """
    method = str(payload.get("method") or "")
    if not (resident_tool_activity_enabled() and method.startswith("item/") and "id" not in payload):
        return None
    return DecodedChunk(tool_activity=True)
