"""Per-session item phase tracking and reasoning/commentary routing for Muse MSP v1."""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from dataclasses import replace
from typing import TypeVar

from core.stdio_resident.protocol_driver import DecodedChunk

MAX_TRACKED_ITEMS: int = 1024

_REASONING_KINDS: frozenset[str] = frozenset({"reasoning", "thought"})
_REASONING_FIELDS: frozenset[str] = frozenset({"reasoning", "thought", "reasoning_content"})
_SUMMARY_FIELD_RE: re.Pattern[str] = re.compile(r"^summary(?:\.[0-9]{1,4})?$")
_DELTA_METHODS: frozenset[str] = frozenset({"item.delta", "item/delta"})

_ChunkT = TypeVar("_ChunkT", bound=DecodedChunk)


def is_reasoning_field(field: object) -> bool:
    """Return True if an item/delta field name carries reasoning or summary text."""
    if not isinstance(field, str):
        return False
    return field in _REASONING_FIELDS or bool(_SUMMARY_FIELD_RE.match(field))


def is_reasoning_delta(params: Mapping[str, object]) -> bool:
    """Return True if an item/delta payload should route to reasoning_content."""
    if is_reasoning_field(params.get("field")):
        return True
    kind = params.get("kind") or params.get("itemKind") or params.get("type")
    if isinstance(kind, str) and kind in _REASONING_KINDS:
        return True
    return params.get("messagePhase") == "commentary"


def extract_reasoning_summary(item: Mapping[str, object]) -> str:
    """Join non-empty string entries of an item's ``summary`` list."""
    raw_summary = item.get("summary")
    if not isinstance(raw_summary, list):
        return ""
    parts = [p for p in raw_summary if isinstance(p, str) and p]
    if not parts:
        return ""
    return "\n\n".join(parts) if len(parts) > 1 else parts[0]


def _extract_item_identity(item: Mapping[str, object]) -> tuple[str, str, str]:
    raw_id = item.get("itemId") or item.get("id")
    raw_kind = item.get("kind") or item.get("type")
    raw_phase = item.get("messagePhase")
    iid = raw_id if isinstance(raw_id, str) else ""
    kind = raw_kind if isinstance(raw_kind, str) else ""
    phase = raw_phase if isinstance(raw_phase, str) else ""
    return iid, kind, phase


class MuseItemRouter:
    """Thread-safe per-session tracker routing Muse reasoning and commentary items."""

    def __init__(self, max_tracked_items: int = MAX_TRACKED_ITEMS) -> None:
        if max_tracked_items <= 0:
            raise ValueError("max_tracked_items must be > 0")
        self._max_tracked_items: int = max_tracked_items
        self._lock: threading.Lock = threading.Lock()
        self._items: dict[str, dict[str, tuple[str, str]]] = {}

    def clear_session(self, session_id: str) -> None:
        """Drop all tracked item metadata for ``session_id``."""
        if not session_id:
            return
        with self._lock:
            self._items.pop(session_id, None)

    def _remember(self, session_id: str, item_id: str, kind: str, phase: str) -> None:
        if not session_id or not item_id:
            return
        with self._lock:
            session_items = self._items.setdefault(session_id, {})
            if item_id not in session_items:
                while len(session_items) >= self._max_tracked_items:
                    oldest = next(iter(session_items))
                    del session_items[oldest]
            session_items[item_id] = (kind, phase)

    def _lookup(self, session_id: str, item_id: str, *, pop: bool = False) -> tuple[str, str]:
        if not session_id or not item_id:
            return ("", "")
        with self._lock:
            session_items = self._items.get(session_id)
            if not session_items:
                return ("", "")
            if pop:
                return session_items.pop(item_id, ("", ""))
            return session_items.get(item_id, ("", ""))

    def route_chunk(
        self,
        chunk: _ChunkT,
        session_id: str,
        method: object,
        params: Mapping[str, object],
    ) -> _ChunkT:
        """Route reasoning/commentary text into ``chunk.reasoning`` using session state."""
        if method == "item/started":
            item = params.get("item")
            if isinstance(item, Mapping):
                iid, kind, phase = _extract_item_identity(item)
                self._remember(session_id, iid, kind, phase)
            return chunk
        if method in _DELTA_METHODS:
            return self._route_delta(chunk, session_id, params)
        if method == "item/completed":
            return self._route_completed(chunk, session_id, params)
        return chunk

    def _route_delta(
        self,
        chunk: _ChunkT,
        session_id: str,
        params: Mapping[str, object],
    ) -> _ChunkT:
        raw_iid = params.get("itemId") or params.get("id")
        iid = raw_iid if isinstance(raw_iid, str) else ""
        tracked_kind, tracked_phase = self._lookup(session_id, iid)
        raw_kind = params.get("kind") or params.get("itemKind") or params.get("type")
        raw_phase = params.get("messagePhase")
        kind = raw_kind if isinstance(raw_kind, str) else tracked_kind
        phase = raw_phase if isinstance(raw_phase, str) else tracked_phase
        should_route = (
            is_reasoning_field(params.get("field"))
            or kind in _REASONING_KINDS
            or phase == "commentary"
        )
        if should_route and chunk.text and not chunk.reasoning:
            return replace(chunk, text="", reasoning=chunk.text)
        return chunk

    def _route_completed(
        self,
        chunk: _ChunkT,
        session_id: str,
        params: Mapping[str, object],
    ) -> _ChunkT:
        item = params.get("item")
        if not isinstance(item, Mapping):
            return chunk
        iid, item_kind, item_phase = _extract_item_identity(item)
        tracked_kind, tracked_phase = self._lookup(session_id, iid, pop=True)
        kind = item_kind or tracked_kind
        phase = item_phase or tracked_phase
        if kind in _REASONING_KINDS and not chunk.reasoning:
            summary_text = extract_reasoning_summary(item)
            if summary_text:
                chunk = replace(chunk, reasoning=summary_text)
        if (kind in _REASONING_KINDS or phase == "commentary") and chunk.text and not chunk.reasoning:
            chunk = replace(chunk, text="", reasoning=chunk.text)
        return chunk
