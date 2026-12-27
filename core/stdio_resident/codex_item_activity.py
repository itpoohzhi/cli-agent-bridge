"""Item-уведомления codex app-server как живой прогресс tool-фазы (TOOL-ACTIVITY-001)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar

from core.stdio_resident.config import resident_tool_activity_enabled
from core.stdio_resident.protocol_driver import DecodedChunk

_active_turn = ContextVar[tuple[str | None, str | None] | None]("_active_turn", default=None)


@contextmanager
def bind_active_turn(thread_id: str | None, turn_id: str | None) -> Iterator[None]:
    token = _active_turn.set((thread_id, turn_id))
    try:
        yield
    finally:
        _active_turn.reset(token)


def item_activity_chunk(payload: Mapping[str, object]) -> DecodedChunk | None:
    """Чанк-активность для item-кадра хода (старт/завершение команды или вызова).

    Kill-switch `BRIDGE_RESIDENT_TOOL_ACTIVITY_ENABLED` (дефолт True) возвращает None —
    прежний обрыв молчаливой tool-фазы по idle_timeout.
    """
    method = str(payload.get("method") or "")
    if not resident_tool_activity_enabled() or not method.startswith("item/") or "id" in payload:
        return None
    active = _active_turn.get()
    if active is not None:
        active_tid, active_turn_id = active
        raw_params = payload.get("params")
        params = raw_params if isinstance(raw_params, Mapping) else {}
        if active_tid is not None and params.get("threadId") != active_tid:
            return None
        turn_id = params.get("turnId")
        if active_turn_id is not None and turn_id is not None and turn_id != active_turn_id:
            return None
    return DecodedChunk(tool_activity=True)
