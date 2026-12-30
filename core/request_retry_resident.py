"""Resident terminal classification before committing persistent history."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, cast

from core.runtime_build_info import GIT_SHA_ENV
from core.stdio_resident.runtime_types import ResidentStreamError
from core.v2_attempt import BridgeResult, classify_turn_result

logger = logging.getLogger(__name__)
_ALLOWED_PHASES: Final[frozenset[str]] = frozenset(
    {"commentary", "final_answer", "analysis"}
)
_ALLOWED_ITEM_TYPES: Final[frozenset[str]] = frozenset(
    {
        "agentMessage",
        "reasoning",
        "commandExecution",
        "fileChange",
        "mcpToolCall",
        "dynamicToolCall",
        "collabAgentToolCall",
        "webSearch",
        "imageView",
        "sleep",
        "imageGeneration",
        "subAgentActivity",
        "hookPrompt",
        "other",
    }
)
_ALLOWED_TURN_STATUSES: Final[frozenset[str]] = frozenset(
    {"completed", "failed", "cancelled", "incomplete", "interrupted", "none"}
)
_MAX_ITEM_TYPES: Final = 16
_SAFE_MODEL_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._:/-]")
_SAFE_ID_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._:-]")
_LEGACY_DIAG_FORMAT: Final = (
    "resident_empty_result_diag model=%s reasoning=%s blocked_native_tools=%d"
    " items=%d last_phase=%s"
)
_V2_DIAG_FORMAT: Final = _LEGACY_DIAG_FORMAT + (
    " req_id=%s release=%s text_len=%d content_parts=%d delta_seen=%d"
    " delta_dropped=%d item_no_turn=%d item_types=%s out_tok=%d"
    " turn_status=%s saw_nonempty_delta=%s"
)


def diag_v2_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get("BRIDGE_EMPTY_RESULT_DIAG_V2", "off").strip().lower() in {
        "1",
        "true",
        "on",
        "yes",
    }


def _sanitize_phase(value: object) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in _ALLOWED_PHASES else "unknown"


def _sanitize_model(value: str) -> str:
    cleaned = _SAFE_MODEL_RE.sub("_", value.strip())[:64]
    return cleaned or "unknown"


def _sanitize_id(value: object) -> str:
    if not isinstance(value, str):
        return "-"
    return _SAFE_ID_RE.sub("", value)[:64] or "-"


def _sanitize_turn_status(value: object) -> str:
    return value if isinstance(value, str) and value in _ALLOWED_TURN_STATUSES else "unknown"


def _sanitize_item_type(value: object) -> str:
    return value if isinstance(value, str) and value in _ALLOWED_ITEM_TYPES else "other"


def _sanitize_item_types(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    unique = dict.fromkeys(_sanitize_item_type(part) for part in value.split(","))
    return ",".join(list(unique)[:_MAX_ITEM_TYPES])


def _as_mapping(value: object) -> Mapping[str, object] | None:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else None


@dataclass(frozen=True, slots=True)
class EmptyResultDiag:
    """Безопасная структурная сводка причин empty_result без текстов и секретов."""

    reasoning_seen: bool = False
    blocked_native_tools: int = 0
    items_seen: int = 0
    last_phase: str | None = None
    model: str = ""
    text_len: int = 0
    content_parts: int = 0
    delta_seen: int = 0
    delta_dropped: int = 0
    item_no_turn: int = 0
    item_types: str = ""
    out_tok: int = -1
    turn_status: str = "none"
    saw_nonempty_delta: bool = False


@dataclass(slots=True)
class EmptyResultDiagAccumulator:
    """Накапливает безопасные диагностические счётчики по ходу resident-стрима."""

    model: str = ""
    reasoning_seen: bool = False
    blocked_native_tools: int = 0
    items_seen: int = 0
    last_phase: str | None = None
    text_len: int = 0
    content_parts: int = 0
    delta_seen: int = 0
    delta_dropped: int = 0
    item_no_turn: int = 0
    out_tok: int = -1
    turn_status: str = "none"
    saw_nonempty_delta: bool = False
    _item_types: list[str] = field(default_factory=list, init=False, repr=False)

    @property
    def item_types(self) -> str:
        return ",".join(self._item_types)

    def observe(self, decoded: object) -> None:
        if getattr(decoded, "reasoning", None):
            self.reasoning_seen = True
        decoded_text: object = getattr(decoded, "text", None)
        # Count decoded text before trimming; never log the text itself.
        frame_text_len = len(decoded_text) if isinstance(decoded_text, str) else 0
        self.text_len += frame_text_len
        self._observe_usage(getattr(decoded, "usage", None))

        raw = _as_mapping(getattr(decoded, "raw", None))
        if raw is None:
            return
        prov = _as_mapping(raw.get("_bridge_provenance"))
        if raw.get("kind") == "suppressed_native_tool_blocked" or (
            prov is not None
            and (
                prov.get("blocked_native_tool") is True
                or prov.get("kind") == "suppressed_native_tool_blocked"
            )
        ):
            self.blocked_native_tools += 1

        phase = prov.get("agent_message_phase") if prov is not None else None
        has_provenance_phase = isinstance(phase, str) and bool(phase)
        if has_provenance_phase:
            self.last_phase = _sanitize_phase(phase)

        method = raw.get("method")
        params = _as_mapping(raw.get("params"))
        if method == "item/completed" or (prov is not None and prov.get("item_completed") is True):
            self._observe_completed_item(params, frame_text_len, has_provenance_phase)
        if method == "item/agentMessage/delta":
            self.delta_seen += 1
            delta = params.get("delta") if params is not None else None
            if isinstance(delta, str) and delta:
                self.saw_nonempty_delta = True
        turn = _as_mapping(params.get("turn")) if params is not None else None
        if turn is not None and "status" in turn:
            self.turn_status = _sanitize_turn_status(turn["status"])

    def _observe_usage(self, value: object) -> None:
        usage = _as_mapping(value)
        if usage is None:
            return
        for key in ("output_tokens", "completion_tokens"):
            count = usage.get(key)
            if isinstance(count, int) and not isinstance(count, bool):
                self.out_tok = max(self.out_tok, count)

    def _observe_completed_item(
        self,
        params: Mapping[str, object] | None,
        frame_text_len: int,
        has_provenance_phase: bool,
    ) -> None:
        self.items_seen += 1
        if params is None or params.get("turnId") is None:
            self.item_no_turn += 1
        item = _as_mapping(params.get("item")) if params is not None else None
        if item is None:
            return
        item_type = _sanitize_item_type(item.get("type"))
        if len(self._item_types) < _MAX_ITEM_TYPES and item_type not in self._item_types:
            self._item_types.append(item_type)
        if item_type != "agentMessage":
            return

        if not has_provenance_phase:
            phase = item.get("phase")
            if isinstance(phase, str) and phase:
                self.last_phase = _sanitize_phase(phase)

        content = item.get("content")
        part_count = len(content) if isinstance(content, list) else 0
        self.content_parts += part_count
        item_text = item.get("text")
        if frame_text_len == 0 and (part_count or (isinstance(item_text, str) and item_text)):
            self.delta_dropped += 1

    def snapshot(self) -> EmptyResultDiag:
        return EmptyResultDiag(
            reasoning_seen=self.reasoning_seen,
            blocked_native_tools=self.blocked_native_tools,
            items_seen=self.items_seen,
            last_phase=_sanitize_phase(self.last_phase),
            model=_sanitize_model(self.model),
            text_len=self.text_len,
            content_parts=self.content_parts,
            delta_seen=self.delta_seen,
            delta_dropped=self.delta_dropped,
            item_no_turn=self.item_no_turn,
            item_types=self.item_types,
            out_tok=self.out_tok,
            turn_status=_sanitize_turn_status(self.turn_status),
            saw_nonempty_delta=self.saw_nonempty_delta,
        )


def check_empty_terminal(
    context: Mapping[str, object] | None,
    has_semantics: bool,
    *,
    diag: EmptyResultDiag | None = None,
) -> None:
    if not context or context.get("_retry_empty_result_detection_enabled") is not True:
        return
    result = classify_turn_result(
        has_text=has_semantics,
        has_reasoning=False,
        has_tool_calls=False,
        has_error=False,
    )
    if result is not BridgeResult.EMPTY_RESULT:
        return

    d = diag if diag is not None else EmptyResultDiag()
    legacy_fields = (
        _sanitize_model(d.model or str(context.get("model") or "")),
        bool(d.reasoning_seen),
        d.blocked_native_tools,
        d.items_seen,
        _sanitize_phase(d.last_phase),
    )
    if diag_v2_enabled():
        req_id = context.get("_request_id") or context.get("request_id") or "-"
        release = os.environ.get(GIT_SHA_ENV) or "-"
        logger.warning(
            _V2_DIAG_FORMAT,
            *legacy_fields,
            _sanitize_id(req_id),
            _sanitize_id(release)[:12],
            d.text_len,
            d.content_parts,
            d.delta_seen,
            d.delta_dropped,
            d.item_no_turn,
            _sanitize_item_types(d.item_types),
            d.out_tok,
            _sanitize_turn_status(d.turn_status),
            d.saw_nonempty_delta is True,
        )
    else:
        logger.warning(_LEGACY_DIAG_FORMAT, *legacy_fields)
    raise ResidentStreamError("empty_result", code="empty_result")
