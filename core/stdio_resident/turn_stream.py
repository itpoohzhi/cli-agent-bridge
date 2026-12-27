"""Byte-preserving assembly of normalized chunks into client-facing stream deltas."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Final, cast

from core.runtime_env import (
    ConfigSnapshotError,
    env_first,
    read_config_snapshot,  # pyright: ignore[reportUnknownVariableType]
)
from core.stdio_resident.protocol_driver import DecodedChunk
from core.turn_usage import TurnUsage
from core.turn_usage_accumulator import UsageAccumulator
from core.v2_attempt import BridgeResult, classify_turn_result

DEFAULT_AGGREGATE_OUTPUT_BYTES: Final[int] = 16 * 1024 * 1024
AGGREGATE_OUTPUT_BYTES_ENV_KEYS: Final[tuple[str, ...]] = ("BRIDGE_STDIO_AGGREGATE_OUTPUT_BYTES", "BRIDGE_AGGREGATE_OUTPUT_BYTES")
_DYNAMIC_CONFIG_KEYS: Final[tuple[str, ...]] = ("BRIDGE_STDIO_AGGREGATE_OUTPUT_BYTES", "aggregate_output_bytes")
DEFAULT_STEP_SEPARATOR: Final[str] = "\n\n"
_DEFAULT_DYNAMIC_CONFIG_PATH: Final[str] = "~/.config/cli-agent-bridge/dynamic_config.json"


class AggregateOutputLimitError(RuntimeError):
    """Typed resource failure raised when assembled output exceeds the byte cap."""

    code: str = "output_limit_exceeded"
    http_status: int = 502

    def __init__(self, limit_bytes: int, total_bytes: int) -> None:
        self.limit_bytes: int = limit_bytes
        self.total_bytes: int = total_bytes
        super().__init__(f"output_limit_exceeded: aggregate output {total_bytes}B exceeds cap {limit_bytes}B")


@dataclass(frozen=True, slots=True)
class StepBoundary:
    """Explicit typed boundary between consecutive logical output steps."""

    separator: str = DEFAULT_STEP_SEPARATOR


@dataclass
class AssembledStreamDelta:
    """One assembled stream update ready for response serialization."""

    content: str = ""
    reasoning_content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)  # pyright: ignore[reportExplicitAny]
    is_terminal: bool = False
    is_tool_stop: bool = False
    usage: TurnUsage | None = None
    total_credits: float | None = None
    bridge_result: BridgeResult | None = None
    pass_boundary: bool = False
    item_id: str = ""
    item_completed: bool = False
    suppressed_turn: bool = False
    blocked_native_tool: bool = False


def _parse_positive_int(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        try:
            value = int(raw.strip())
        except ValueError:
            return None
        return value if value > 0 else None
    return None


def _load_dynamic_snapshot(cfg_path: str) -> Mapping[str, object] | None:
    try:
        raw: object = read_config_snapshot(cfg_path)  # pyright: ignore[reportUnknownVariableType]
    except ConfigSnapshotError:
        return None
    return cast(Mapping[str, object], raw) if isinstance(raw, Mapping) else None


def _sizing_aggregate_bytes(raw: object) -> int | None:
    if raw is None or (mode := getattr(raw, "mode", None)) not in (None, "enforce"):
        return None
    dec: object = getattr(raw, "applied", None) if mode == "enforce" else raw
    val: object = getattr(getattr(getattr(dec, "bytes", None), "output", None), "aggregate_output_bytes", None)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ValueError("aggregate_output_bytes must be > 0")
    return val


def resolve_aggregate_output_bytes(
    environ: Mapping[str, str] | None = None,
    *,
    default: int = DEFAULT_AGGREGATE_OUTPUT_BYTES,
    sizing_decision: object = None,
) -> int:
    """Resolve configurable aggregate UTF-8 output byte cap from dynamic config or env."""
    if (sized := _sizing_aggregate_bytes(sizing_decision)) is not None:
        return sized
    env = os.environ if environ is None else environ
    cfg_path = env.get("BRIDGE_DYNAMIC_CONFIG_PATH") or os.path.expanduser(_DEFAULT_DYNAMIC_CONFIG_PATH)
    snapshot = _load_dynamic_snapshot(cfg_path)
    if snapshot is not None:
        for key in _DYNAMIC_CONFIG_KEYS:
            parsed = _parse_positive_int(snapshot.get(key))
            if parsed is not None:
                return parsed
    found = env_first(env, AGGREGATE_OUTPUT_BYTES_ENV_KEYS)
    if found is not None:
        parsed = _parse_positive_int(found[1])
        if parsed is not None:
            return parsed
    return default


def _is_chunk_step_boundary(chunk: DecodedChunk) -> bool:
    if getattr(chunk, "step_boundary", False) is True:
        return True
    raw: object = getattr(chunk, "raw", None)
    if not isinstance(raw, Mapping):
        return False
    mapping = cast(Mapping[str, object], raw)
    return mapping.get("step_boundary") is True or mapping.get("type") == "step_boundary"


def _delta_utf8_bytes(delta: AssembledStreamDelta) -> int:
    total = len(delta.content.encode("utf-8")) + len(delta.reasoning_content.encode("utf-8"))
    if delta.tool_calls:
        total += len(json.dumps(delta.tool_calls, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return total


_MUSE_DELTA_METHODS: frozenset[str] = frozenset({"item/delta", "item.delta", "run.output.delta"})


def _muse_completed_item_id(params: Mapping[str, object]) -> str:
    item = params.get("item")
    if isinstance(item, Mapping):
        item_map = cast(Mapping[str, object], item)
        item_id = item_map.get("itemId") or item_map.get("id")
        if item_id and not isinstance(item_id, bool):
            return str(item_id)
    raw_id = params.get("itemId")
    return str(raw_id) if raw_id and not isinstance(raw_id, bool) else ""


def _muse_reasoning_key(raw: object) -> tuple[bool, tuple[str, str]] | None:
    """Return ``(is_delta, (item_id, field))`` for Muse item events, else None."""
    if not isinstance(raw, Mapping):
        return None
    mapping = cast(Mapping[str, object], raw)
    method = mapping.get("method")
    if method in _MUSE_DELTA_METHODS:
        params = mapping.get("params")
        if not isinstance(params, Mapping):
            return True, ("", "")
        params_map = cast(Mapping[str, object], params)
        item_id = params_map.get("itemId") or ""
        item_field = params_map.get("field") or ""
        return True, (str(item_id), str(item_field))
    if method == "item/completed":
        params = mapping.get("params")
        if not isinstance(params, Mapping):
            return False, ("", "")
        return False, (_muse_completed_item_id(cast(Mapping[str, object], params)), "")
    return None


def _muse_item_event(raw: object) -> tuple[bool, str] | None:
    if not isinstance(raw, Mapping):
        return None
    mapping = cast(Mapping[str, object], raw)
    method = mapping.get("method")
    if method in _MUSE_DELTA_METHODS:
        params = mapping.get("params")
        if not isinstance(params, Mapping):
            return True, ""
        params_map = cast(Mapping[str, object], params)
        item_id = params_map.get("itemId")
        return True, str(item_id or "")
    if method == "item/completed":
        params = mapping.get("params")
        if not isinstance(params, Mapping):
            return False, ""
        return False, _muse_completed_item_id(cast(Mapping[str, object], params))
    return None


def _reasoning_separator(tail: str, incoming: str) -> str:
    """Blank-line separator that tops up whatever newlines already border the join."""
    if incoming.startswith("\n\n") or tail.endswith("\n\n"):
        return ""
    have = (1 if tail.endswith("\n") else 0) + (1 if incoming.startswith("\n") else 0)
    return "\n" * max(0, 2 - have)


class TurnStreamAssembler:
    """Byte-preserving stream assembler with typed step boundaries and aggregate byte cap."""

    def __init__(
        self,
        on_activity: Callable[[], None] | None = None,
        *,
        aggregate_output_bytes: int | None = None,
        step_separator: str = DEFAULT_STEP_SEPARATOR,
        usage_enabled: bool = True,
        sizing_decision: object = None,
    ) -> None:
        cap = resolve_aggregate_output_bytes(sizing_decision=sizing_decision) if aggregate_output_bytes is None else aggregate_output_bytes
        if cap <= 0:
            raise ValueError("aggregate_output_bytes must be > 0")
        self._on_activity: Callable[[], None] | None = on_activity
        self._aggregate_output_bytes: int = cap
        self._step_separator: str = step_separator
        self._usage_enabled: bool = usage_enabled
        self._usage_accumulator: UsageAccumulator = UsageAccumulator()
        self._total_credits: float | None = None
        self._saw_tool_calls: bool = False
        self._saw_reasoning_content: bool = False
        self._saw_error: bool = False
        self._has_emitted_content: bool = False
        self._pending_step_separator: str = ""
        self._last_content_tail: str = ""
        self._aggregate_bytes: int = 0
        self._last_was_delta: bool = False
        self._last_item_id: str = ""
        self._has_emitted_reasoning: bool = False
        self._last_reasoning_tail: str = ""
        self._last_reasoning_was_delta: bool = False
        self._last_reasoning_key: tuple[str, str] = ("", "")
        self._bridge_result: BridgeResult | None = None

    @property
    def current_usage(self) -> TurnUsage | None:
        """Latest valid TurnUsage observed in this turn (None if disabled/absent)."""
        if not self._usage_enabled:
            return None
        current = self._usage_accumulator.current
        if current is not None and self._total_credits is not None:
            return replace(current, total_credits=self._total_credits)
        return current

    @property
    def current_total_credits(self) -> float | None:
        """Latest valid quota total_credits observed in this turn (None if disabled/absent)."""
        return self._total_credits if self._usage_enabled else None

    @property
    def aggregate_bytes(self) -> int:
        """Total UTF-8 bytes emitted across content, reasoning, and tool payloads."""
        return self._aggregate_bytes

    @property
    def aggregate_output_bytes(self) -> int:
        """Configured maximum aggregate UTF-8 byte budget for this turn."""
        return self._aggregate_output_bytes

    @property
    def bridge_result(self) -> BridgeResult | None:
        """Terminal classification of this turn (None until a terminal chunk arrives)."""
        return self._bridge_result

    def mark_step_boundary(self, separator: str | None = None) -> None:
        """Arm an explicit typed step boundary for the next content delta."""
        if self._has_emitted_content:
            self._pending_step_separator = self._step_separator if separator is None else separator

    def process_chunk(self, chunk: DecodedChunk | StepBoundary) -> AssembledStreamDelta:
        """Assemble one normalized chunk or typed step boundary into a response delta."""
        if isinstance(chunk, StepBoundary):
            self.mark_step_boundary(chunk.separator)
            return AssembledStreamDelta()
        raw_obj: object = getattr(chunk, "raw", None)
        raw_prov = cast(Mapping[str, object], raw_obj).get("_bridge_provenance") if isinstance(raw_obj, Mapping) else None
        prov = cast(Mapping[str, object], raw_prov) if isinstance(raw_prov, Mapping) else None
        if _is_chunk_step_boundary(chunk) or (prov is not None and prov.get("pass_boundary") is True):
            self.mark_step_boundary()
        if (chunk.text or chunk.reasoning or chunk.tool_calls or chunk.progress) and self._on_activity is not None:
            self._on_activity()
        if self._usage_enabled:
            raw_credits = getattr(chunk, "total_credits", None)
            if raw_credits is None and chunk.usage is not None:
                raw_credits = getattr(chunk.usage, "total_credits", None)
            if not isinstance(raw_credits, bool) and isinstance(raw_credits, (int, float)):
                credits_val = float(raw_credits)
                if math.isfinite(credits_val) and credits_val >= 0.0:
                    self._total_credits = round((self._total_credits or 0.0) + credits_val, 10)
            if chunk.usage is not None:
                self._usage_accumulator.observe(chunk.usage)
        raw_id = prov.get("item_id") if prov is not None else None
        delta = AssembledStreamDelta(
            is_terminal=chunk.is_terminal, is_tool_stop=chunk.is_tool_stop,
            usage=self.current_usage if chunk.is_terminal else None,
            total_credits=self.current_total_credits if chunk.is_terminal else None,
            pass_boundary=bool(prov.get("pass_boundary")) if prov is not None else False,
            item_id=raw_id if isinstance(raw_id, str) else "",
            item_completed=bool(prov.get("item_completed")) if prov is not None else False,
            suppressed_turn=bool(prov.get("suppressed_turn")) if prov is not None else False,
            blocked_native_tool=bool(prov.get("blocked_native_tool")) if prov is not None else False,
        )
        if chunk.tool_calls:
            self._saw_tool_calls = True
            delta.tool_calls = list(chunk.tool_calls)
        if chunk.reasoning:
            self._append_reasoning(delta, chunk)
        if chunk.text:
            self._apply_muse_item_boundary(chunk)
            self._append_text(delta, chunk.text)
        if delta.reasoning_content:
            self._saw_reasoning_content = True
        if chunk.error:
            self._saw_error = True
        if chunk.is_terminal:
            delta.bridge_result = self._classify()
        self._account_bytes(delta)
        return delta

    def finalize(self) -> BridgeResult:
        """Классифицирует ход при EOF без терминального чанка (идемпотентно)."""
        if self._bridge_result is not None:
            return self._bridge_result
        return self._classify()

    def _classify(self) -> BridgeResult:
        result = classify_turn_result(
            has_text=self._has_emitted_content, has_reasoning=self._saw_reasoning_content,
            has_tool_calls=self._saw_tool_calls, has_error=self._saw_error,
        )
        self._bridge_result = result
        return result

    def _apply_muse_item_boundary(self, chunk: DecodedChunk) -> None:
        if self._saw_tool_calls:
            return
        event = _muse_item_event(getattr(chunk, "raw", None))
        if event is None:
            return
        is_delta, cur_item_id = event
        same_delta = is_delta and self._last_was_delta and (not cur_item_id or cur_item_id == self._last_item_id)
        same_completed = not is_delta and self._last_was_delta and bool(cur_item_id) and cur_item_id == self._last_item_id
        tail_ch = self._last_content_tail[-1:]
        if not (same_delta or same_completed) and self._has_emitted_content and tail_ch not in ("", "\n", " "):
            self.mark_step_boundary("\n\n")
        self._last_was_delta = is_delta
        self._last_item_id = cur_item_id if is_delta else ""

    def _append_reasoning(self, delta: AssembledStreamDelta, chunk: DecodedChunk) -> None:
        """Append reasoning text, separating distinct Muse items/summary fields by a blank line."""
        text = chunk.reasoning
        event = _muse_reasoning_key(getattr(chunk, "raw", None))
        if event is not None:
            is_delta, key = event
            same_delta = is_delta and self._last_reasoning_was_delta and key == self._last_reasoning_key
            same_completed = not is_delta and self._last_reasoning_was_delta and bool(key[0]) and key[0] == self._last_reasoning_key[0]
            if not (same_delta or same_completed) and self._has_emitted_reasoning:
                text = _reasoning_separator(self._last_reasoning_tail, text) + text
            self._last_reasoning_was_delta = is_delta
            self._last_reasoning_key = key if is_delta else ("", "")
        else:
            self._last_reasoning_was_delta = False
            self._last_reasoning_key = ("", "")
        delta.reasoning_content += text
        self._has_emitted_reasoning = True
        self._last_reasoning_tail = (self._last_reasoning_tail + text)[-2:]

    def _append_text(self, delta: AssembledStreamDelta, text: str) -> None:
        if self._saw_tool_calls:
            delta.reasoning_content += text
            return
        content = text
        sep = self._pending_step_separator
        if sep and self._has_emitted_content:
            if not self._last_content_tail.endswith(sep) and not content.startswith(sep):
                content = sep + content
            self._pending_step_separator = ""
        delta.content = content
        self._has_emitted_content = True
        tail_window = max(len(self._step_separator), 2)
        self._last_content_tail = (self._last_content_tail + content)[-tail_window:]

    def _account_bytes(self, delta: AssembledStreamDelta) -> None:
        next_total = self._aggregate_bytes + _delta_utf8_bytes(delta)
        if next_total > self._aggregate_output_bytes:
            raise AggregateOutputLimitError(self._aggregate_output_bytes, next_total)
        self._aggregate_bytes = next_total
