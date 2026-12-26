"""Детерминированный windowed-rebase истории вложений (чистый домен без I/O).

Политика `OPEN-04` / `D-k2-12`: текущий ход не вытесняется никогда, старые блоки
удерживаются только в пределах окна ходов и байтового бюджета, повторяющиеся
`sha256` заменяются видимым маркером дедупликации, вытесненные — маркером
omission. Все пороги читаются из `AttachmentSettings`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from core.attachment_contract import (
    AttachmentBlock,
    AttachmentSet,
    AttachmentSettings,
    HistoryMarker,
    HistoryPlan,
    make_attachment_error,
)

__all__ = ("canonicalize_history",)

_REASON_TEXT_ONLY: Final[str] = "text_only"
_REASON_CURRENT_TURN: Final[str] = "current_turn"
_REASON_WINDOWED_REBASE: Final[str] = "windowed_rebase"
_REASON_WINDOW_DISABLED: Final[str] = "history_window_disabled"
_MARK_DEDUPLICATED: Final[str] = "deduplicated"
_MARK_OMITTED: Final[str] = "omitted"


@dataclass(slots=True)
class _Rebase:
    """Внутреннее состояние сборки плана (не публичный DTO и не хранилище)."""

    blocks: list[AttachmentBlock]
    markers: list[HistoryMarker]
    seen: set[str]
    active_bytes: int
    deduped_count: int = 0
    evicted_count: int = 0


def _marker(block: AttachmentBlock, reason: str, settings: AttachmentSettings) -> HistoryMarker:
    """Строит видимый маркер с turn/idx/mime/bytes/усечённым digest."""
    text = (
        f"[attachment {reason} turn={block.source_turn} idx={block.source_index} "
        f"mime={block.mime} bytes={block.byte_length} "
        f"sha256={block.sha256[:settings.history_digest_preview_chars]}]"
    )
    return HistoryMarker(
        source_turn=block.source_turn,
        source_index=block.source_index,
        sha256=block.sha256,
        byte_length=block.byte_length,
        mime=block.mime,
        kind=block.kind,
        text=text,
    )


def _newest_first(history: Sequence[AttachmentBlock]) -> tuple[AttachmentBlock, ...]:
    """Детерминированный порядок старых блоков: от новых к старым."""
    return tuple(
        sorted(history, key=lambda item: (item.source_turn, item.source_index), reverse=True)
    )


def _max_turn(current: Sequence[AttachmentBlock], history: Sequence[AttachmentBlock]) -> int:
    """Максимальный `source_turn` среди текущих и исторических блоков."""
    turns = [item.source_turn for item in current]
    turns.extend(item.source_turn for item in history)
    return max(turns) if turns else 0


def _out_of_window(block: AttachmentBlock, max_turn: int, settings: AttachmentSettings) -> bool:
    """Ход старше окна (или окно `<= 1`) — блок не удерживается."""
    if settings.history_window_turns <= 1:
        return True
    return max_turn - block.source_turn >= settings.history_window_turns


def _over_budget(state: _Rebase, block: AttachmentBlock, settings: AttachmentSettings) -> bool:
    """Добавление блока превысит байтовый бюджет истории."""
    return state.active_bytes + block.byte_length > settings.history_max_bytes


def _apply_blocks(
    state: _Rebase,
    blocks: Sequence[AttachmentBlock],
    settings: AttachmentSettings,
    max_turn: int | None = None,
) -> None:
    """Дедуплицирует оба набора. Окно и вытеснение применяются только к истории."""
    for block in blocks:
        if block.sha256 in state.seen:
            state.markers.append(_marker(block, _MARK_DEDUPLICATED, settings))
            state.deduped_count += 1
        elif max_turn is not None and (
            _out_of_window(block, max_turn, settings) or _over_budget(state, block, settings)
        ):
            state.markers.append(_marker(block, _MARK_OMITTED, settings))
            state.evicted_count += 1
        else:
            state.seen.add(block.sha256)
            state.blocks.append(block)
            state.active_bytes += block.byte_length


def _active_set(state: _Rebase) -> AttachmentSet:
    """Детерминированная сборка активного набора: блоки, маркеры и итоги."""
    blocks = tuple(state.blocks)
    return AttachmentSet(
        blocks=blocks,
        markers=tuple(state.markers),
        total_bytes=state.active_bytes,
        total_tokens=sum(item.token_estimate for item in blocks),
        images_present=sum(1 for item in blocks if item.kind == "image"),
        documents_present=sum(1 for item in blocks if item.kind == "document"),
    )


def _plan(state: _Rebase, reason: str) -> HistoryPlan:
    """Собирает `HistoryPlan`; при 0 вложений и 0 маркеров — `text_only`."""
    active = _active_set(state)
    markers = active.markers
    multimodal = (
        active.images_present > 0
        or active.documents_present > 0
        or state.evicted_count > 0
    )
    if not multimodal and not markers:
        reason = _REASON_TEXT_ONLY
    return HistoryPlan(
        active_set=active,
        markers=markers,
        rebase=multimodal,
        ephemeral=multimodal,
        reason=reason,
        deduped_count=state.deduped_count,
        evicted_count=state.evicted_count,
    )


def _reject_unsafe_history(
    current_bytes: int,
    history: Sequence[AttachmentBlock],
    settings: AttachmentSettings,
) -> None:
    """Fail-closed при выключенном окне: старая сумма истории не отправляется молча."""
    if not history:
        return
    total = current_bytes + sum(item.byte_length for item in history)
    if total > settings.history_max_bytes:
        raise make_attachment_error(
            "attachment_history_budget",
            "История вложений превышает бюджет при выключенном окне",
            f"history_bytes={total} budget={settings.history_max_bytes}",
        )


def canonicalize_history(
    history_blocks: Sequence[AttachmentBlock],
    current_blocks: Sequence[AttachmentBlock],
    settings: AttachmentSettings,
    *,
    current_turn: int | None = None,
) -> HistoryPlan:
    """Сохраняет уникальные блоки текущего хода и учитывает ходы без вложений."""
    current = tuple(current_blocks)
    state = _Rebase(blocks=[], markers=[], seen=set(), active_bytes=0)
    _apply_blocks(state, current, settings)
    current_bytes = state.active_bytes
    if current_bytes > settings.history_max_bytes:
        raise make_attachment_error(
            "attachment_history_budget",
            "Текущий ход превышает бюджет истории вложений",
            f"current_bytes={current_bytes} budget={settings.history_max_bytes}",
        )
    if not settings.history_window_enabled:
        _reject_unsafe_history(current_bytes, history_blocks, settings)
        for block in history_blocks:
            state.markers.append(_marker(block, _MARK_OMITTED, settings))
            state.evicted_count += 1
        return _plan(state, _REASON_WINDOW_DISABLED)
    if history_blocks:
        ordered = _newest_first(history_blocks)
        max_turn = current_turn if current_turn is not None else _max_turn(current, ordered)
        _apply_blocks(state, ordered, settings, max_turn)
        if state.markers:
            return _plan(state, _REASON_WINDOWED_REBASE)
    return _plan(state, _REASON_CURRENT_TURN)
