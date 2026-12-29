"""Resident terminal classification before committing persistent history."""
from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, cast

from core.stdio_resident.runtime_types import ResidentStreamError
from core.v2_attempt import BridgeResult, classify_turn_result

logger = logging.getLogger(__name__)
_ALLOWED_PHASES: Final[frozenset[str]] = frozenset({"commentary", "final_answer", "analysis"})
_SAFE_MODEL_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._:/-]")


def _sanitize_phase(value: str | None) -> str | None:
    if value is None:
        return None
    return value if value in _ALLOWED_PHASES else "unknown"


def _sanitize_model(value: str) -> str:
    cleaned = _SAFE_MODEL_RE.sub("_", value.strip())[:64]
    return cleaned or "unknown"


@dataclass(frozen=True, slots=True)
class EmptyResultDiag:
    """Безопасная структурная сводка причин empty_result без текстов и секретов."""

    reasoning_seen: bool = False
    blocked_native_tools: int = 0
    items_seen: int = 0
    last_phase: str | None = None
    model: str = ""


@dataclass(slots=True)
class EmptyResultDiagAccumulator:
    """Накапливает безопасные диагностические счётчики по ходу resident-стрима."""

    model: str = ""
    reasoning_seen: bool = False
    blocked_native_tools: int = 0
    items_seen: int = 0
    last_phase: str | None = None

    def observe(self, decoded: object) -> None:
        if getattr(decoded, "reasoning", None):
            self.reasoning_seen = True
        raw_obj: object = getattr(decoded, "raw", None)
        raw = cast(Mapping[str, object], raw_obj) if isinstance(raw_obj, Mapping) else None
        prov_obj = raw.get("_bridge_provenance") if raw is not None else None
        prov = cast(Mapping[str, object], prov_obj) if isinstance(prov_obj, Mapping) else None
        is_blocked = bool(
            (prov is not None and (prov.get("blocked_native_tool") is True or prov.get("kind") == "suppressed_native_tool_blocked"))
            or (raw is not None and raw.get("kind") == "suppressed_native_tool_blocked")
        )
        if is_blocked:
            self.blocked_native_tools += 1
        item_completed = bool(
            (prov is not None and prov.get("item_completed") is True)
            or (raw is not None and raw.get("method") == "item/completed")
        )
        if item_completed:
            self.items_seen += 1
        phase = prov.get("agent_message_phase") if prov is not None else None
        if isinstance(phase, str) and phase:
            self.last_phase = _sanitize_phase(phase)
        elif item_completed and raw is not None:
            params = raw.get("params")
            item = cast(Mapping[str, object], params).get("item") if isinstance(params, Mapping) else None
            if isinstance(item, Mapping):
                item_map = cast(Mapping[str, object], item)
                item_phase = item_map.get("phase") if item_map.get("type") == "agentMessage" else None
                if isinstance(item_phase, str) and item_phase:
                    self.last_phase = _sanitize_phase(item_phase)

    def snapshot(self) -> EmptyResultDiag:
        return EmptyResultDiag(
            reasoning_seen=self.reasoning_seen,
            blocked_native_tools=self.blocked_native_tools,
            items_seen=self.items_seen,
            last_phase=_sanitize_phase(self.last_phase),
            model=_sanitize_model(self.model),
        )


def check_empty_terminal(
    context: Mapping[str, object] | None,
    has_semantics: bool,
    *,
    diag: EmptyResultDiag | None = None,
) -> None:
    if not context or context.get("_retry_empty_result_detection_enabled") is not True:
        return
    result = classify_turn_result(has_text=has_semantics, has_reasoning=False, has_tool_calls=False, has_error=False)
    if result is BridgeResult.EMPTY_RESULT:
        d = diag if diag is not None else EmptyResultDiag()
        model = _sanitize_model(d.model or str(context.get("model") or ""))
        last_phase = _sanitize_phase(d.last_phase)
        logger.warning(
            "resident_empty_result_diag model=%s reasoning=%s blocked_native_tools=%d items=%d last_phase=%s",
            model,
            d.reasoning_seen,
            d.blocked_native_tools,
            d.items_seen,
            last_phase,
        )
        raise ResidentStreamError("empty_result", code="empty_result")
