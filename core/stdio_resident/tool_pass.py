"""Универсальное агент-агностичное ядро фрейминга и леджера проходов tool_call."""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, cast

from core.stdio_resident.cross_item_guard import read_strict_cross_item_guard_flag

LedgerMode = Literal["active", "shadow", "legacy"]
_MODES: dict[str, LedgerMode] = {"shadow": "shadow", "legacy": "legacy"}
_OPEN_TAG, _CLOSE_TAG = "<tool_call>", "</tool_call>"
_NAME_OPEN, _NAME_CLOSE = "<name>", "</name>"
_ARGS_OPEN, _ARGS_CLOSE = "<arguments>", "</arguments>"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

class ToolPassError(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        self.code: str = code
        super().__init__(f"{code}: {message}" if message else code)
def _parse_mode(raw: str | None) -> LedgerMode:
    return _MODES.get((raw or "").strip().lower(), "active")
def _parse_positive_int(raw: str | None, default: int) -> int:
    try:
        value = int((raw or "").strip())
    except ValueError:
        return default
    return value if value > 0 else default
def _parse_bool(raw: str | None, default: bool) -> bool:
    val = (raw or "").strip().lower()
    return True if val in _TRUE_VALUES else (False if val in _FALSE_VALUES else default)

@dataclass(frozen=True, slots=True)
class BridgeTurnConfig:
    mode: LedgerMode = "active"
    max_item_bytes: int = 131072
    max_ledger_entries: int = 1024
    strict_epoch: bool = True
    max_open_items: int = 128
    strict_cross_item_guard: bool = False
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> BridgeTurnConfig:
        src: Mapping[str, str] = os.environ if env is None else env
        return cls(_parse_mode(src.get("BRIDGE_TURN_LEDGER_MODE")),
                   _parse_positive_int(src.get("BRIDGE_ITEM_MAX_BYTES"), 131072),
                   _parse_positive_int(src.get("BRIDGE_LEDGER_MAX_ENTRIES"), 1024),
                   _parse_bool(src.get("BRIDGE_FSM_STRICT_EPOCH"), True),
                   _parse_positive_int(src.get("BRIDGE_MAX_OPEN_ITEMS"), 128),
                   read_strict_cross_item_guard_flag(src))
@dataclass(frozen=True, slots=True)
class ParsedToolCall:
    name: str
    arguments_json: str
    item_id: str
    @property
    def signature(self) -> tuple[str, str]:
        return self.name, self.arguments_json
@dataclass(frozen=True, slots=True)
class CanonicalToolCall:
    id: str
    name: str
    arguments: str
    def to_openai_dict(self) -> dict[str, object]:
        return {"id": self.id, "type": "function", "function": {"name": self.name, "arguments": self.arguments}}
@dataclass(frozen=True, slots=True)
class TurnOutcomeSnapshot:
    epoch: int
    mode: LedgerMode
    calls: tuple[CanonicalToolCall, ...]
    usage: dict[str, int] | None
    suppressed_boundary_seen: bool
    def openai_tool_calls(self) -> list[dict[str, object]]:
        return [call.to_openai_dict() for call in self.calls]
def make_turn_call_id(seed: str, index: int) -> str:
    digest = hashlib.sha256(f"{seed}:{index}".encode("utf-8")).hexdigest()[:24]
    return f"call_{digest}"
def _extract_tag(body: str, open_tag: str, close_tag: str, *, from_end: bool = False) -> str | None:
    if (start := body.find(open_tag)) == -1:
        return None
    content_start = start + len(open_tag)
    end = (body.rfind if from_end else body.find)(close_tag, content_start)
    return None if end == -1 else body[content_start:end]
def _parse_single_body(text: str, item_id: str) -> ParsedToolCall | None:
    try:
        if text.startswith("{"):
            obj: object = json.loads(text)
            fields: dict[str, object] = cast("dict[str, object]", obj) if isinstance(obj, dict) else {}
            name, raw_args = fields.get("name"), fields.get("arguments")
        else:
            name = _extract_tag(text, _NAME_OPEN, _NAME_CLOSE)
            raw_args = _extract_tag(text, _ARGS_OPEN, _ARGS_CLOSE, from_end=True)
        if not isinstance(name, str) or not (clean_name := name.strip()):
            return None
        args: object = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
    except json.JSONDecodeError:
        return None
    if not isinstance(args, dict):
        return None
    return ParsedToolCall(clean_name, json.dumps(cast("dict[str, object]", args), sort_keys=True, ensure_ascii=False), item_id)
def _parse_tool_call_body(body: str, item_id: str) -> ParsedToolCall | None:
    stripped = body.strip()
    parsed = _parse_single_body(stripped, item_id)
    if parsed is not None or _OPEN_TAG not in stripped:
        return parsed
    return _parse_single_body(stripped.rsplit(_OPEN_TAG, 1)[-1].strip(), item_id)
@dataclass(slots=True)
class _ItemStreamState:
    bytes_seen: int = 0
    in_call: bool = False
    tail: str = ""
    body_parts: list[str] = field(default_factory=list[str])
def _advance_outside(state: _ItemStreamState, chunk: str, pos: int) -> int:
    open_idx = chunk.find(_OPEN_TAG, pos)
    if open_idx == -1:
        state.tail = chunk[max(pos, len(chunk) - len(_OPEN_TAG) + 1):]
        return len(chunk)
    state.in_call = True
    state.body_parts.clear()
    return open_idx + len(_OPEN_TAG)
def _advance_inside(state: _ItemStreamState, chunk: str, pos: int, item_id: str, out: list[ParsedToolCall]) -> int:
    close_idx = chunk.find(_CLOSE_TAG, pos)
    if close_idx == -1:
        split_at = max(pos, len(chunk) - len(_CLOSE_TAG) + 1)
        if split_at > pos:
            state.body_parts.append(chunk[pos:split_at])
        state.tail = chunk[split_at:]
        return len(chunk)
    if close_idx > pos:
        state.body_parts.append(chunk[pos:close_idx])
    raw_body, state.in_call = "".join(state.body_parts), False
    state.body_parts.clear()
    parsed = _parse_tool_call_body(raw_body, item_id)
    if parsed is not None:
        out.append(parsed)
    return close_idx + len(_CLOSE_TAG)
class ItemXmlFramer:
    def __init__(self, max_item_bytes: int = 131072, max_open_items: int = 128) -> None:
        self._max_item_bytes: int = max_item_bytes
        self._max_open_items: int = max_open_items
        self._states: dict[str, _ItemStreamState] = {}
        self.saw_open_tag: bool = False
    def feed(self, item_id: str, delta: str) -> list[ParsedToolCall]:
        if item_id not in self._states and len(self._states) >= self._max_open_items:
            raise ToolPassError("E_BUDGET", f"open items exceeded {self._max_open_items}")
        state = self._states.setdefault(item_id, _ItemStreamState())
        delta_bytes = len(delta) if delta.isascii() else len(delta.encode("utf-8"))
        if state.bytes_seen + delta_bytes > self._max_item_bytes:
            raise ToolPassError("E_BUDGET", f"item {item_id} exceeded {self._max_item_bytes} bytes")
        state.bytes_seen += delta_bytes
        if not delta:
            return []
        chunk, state.tail, pos = state.tail + delta, "", 0
        out: list[ParsedToolCall] = []
        while pos < len(chunk):
            if state.in_call:
                pos = _advance_inside(state, chunk, pos, item_id, out)
            else:
                pos = _advance_outside(state, chunk, pos)
                if state.in_call:
                    self.saw_open_tag = True
        return out
    def close_item(self, item_id: str) -> bool:
        state = self._states.pop(item_id, None)
        return bool(state is not None and state.in_call)
    def active_item_count(self) -> int:
        return len(self._states)
def _call_payload_hash(call: ParsedToolCall) -> str:
    payload = f"{call.item_id}\0{call.name}\0{call.arguments_json}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
class ToolPassLedger:
    def __init__(self, config: BridgeTurnConfig | None = None) -> None:
        self._config: BridgeTurnConfig = config if config is not None else BridgeTurnConfig()
        self._epoch = self._pass_index = 0
        self._active_open = self._suppressed_boundary = False
        self._canceled_epochs: set[int] = set()
        self._seen_events: dict[tuple[int, str, int], str] = {}
        self._passes: list[list[ParsedToolCall]] = [[]]
        self._last_usage_key: tuple[int, int] | None = None
        self._last_usage: dict[str, int] | None = None
        self._committed: TurnOutcomeSnapshot | None = None
        self.send_start_count = self.send_cancel_count = self.stale_drop_count = 0
        self.terminal_publications = self.reconciled_drop_count = self.identity_conflict_count = 0
    def _reset_epoch_buffers(self, epoch: int) -> None:
        self._epoch, self._pass_index, self._suppressed_boundary = epoch, 0, False
        self._passes = [[]]
        self._last_usage_key = self._last_usage = None
    def start(self, epoch: int) -> str:
        if self._committed is not None or epoch < self._epoch or epoch in self._canceled_epochs:
            self.stale_drop_count += 1
            return "STALE_DROP"
        if epoch == self._epoch and (self._active_open or self.send_start_count > 0):
            return "IDEMPOTENT_NOOP"
        if epoch > self._epoch and self._active_open and self._config.strict_epoch:
            raise ToolPassError("F_FSM_I2_CONFLICT", f"epoch {self._epoch} is open; cannot start epoch {epoch}")
        if epoch > self._epoch:
            self._reset_epoch_buffers(epoch)
        self._active_open = True
        self.send_start_count += 1
        return "SEND_START"
    def cancel(self, epoch: int) -> str:
        if epoch == self._epoch and epoch in self._canceled_epochs:
            return "IDEMPOTENT_NOOP"
        if self._committed is not None or epoch != self._epoch or not self._active_open:
            self.stale_drop_count += 1
            return "STALE_DROP"
        self._active_open = False
        self._canceled_epochs.add(epoch)
        self.send_cancel_count += 1
        return "SEND_CANCEL"
    def mark_pass_boundary(self, *, suppressed: bool) -> None:
        if self._committed is not None or not suppressed:
            return
        self._suppressed_boundary = True
        if not self._passes[-1]:
            return
        self._pass_index += 1
        self._passes.append([])
    def record_call(self, epoch: int, item_id: str, seq: int, call: ParsedToolCall) -> bool:
        if (
            self._committed is not None or not self._active_open
            or epoch != self._epoch or epoch in self._canceled_epochs
        ):
            self.stale_drop_count += 1
            return False
        key, payload_hash = (epoch, item_id, seq), _call_payload_hash(call)
        if (existing_hash := self._seen_events.get(key)) is not None:
            if existing_hash != payload_hash:
                self.identity_conflict_count += 1
                raise ToolPassError("E_IDENTITY_CONFLICT", f"conflicting payload for {key}")
            return False
        if len(self._seen_events) >= self._config.max_ledger_entries:
            raise ToolPassError("E_BUDGET", f"ledger max entries {self._config.max_ledger_entries}")
        self._seen_events[key] = payload_hash
        self._passes[self._pass_index].append(call)
        return True
    def record_usage(self, epoch: int, seq: int, usage: Mapping[str, int] | None) -> bool:
        if self._committed is not None or epoch != self._epoch or epoch in self._canceled_epochs:
            self.stale_drop_count += 1
            return False
        if not usage or any(v < 0 for v in usage.values()) or sum(usage.values()) <= 0:
            return False
        key = (epoch, seq)
        if self._last_usage_key is not None and key < self._last_usage_key:
            return False
        self._last_usage_key, self._last_usage = key, dict(usage)
        return True
    def _merge_subsequent_pass(
        self, subsequent: list[ParsedToolCall], seen_counts: Counter[tuple[str, str]],
        selected: list[ParsedToolCall],
    ) -> None:
        remaining = Counter(seen_counts)
        for call in subsequent:
            signature = call.signature
            if remaining[signature] > 0:
                remaining[signature] -= 1
                self.reconciled_drop_count += 1
            else:
                selected.append(call)
                seen_counts[signature] += 1
    def _reconcile_calls(self) -> list[ParsedToolCall]:
        non_empty = [pass_calls for pass_calls in self._passes if pass_calls]
        if not self._suppressed_boundary or len(non_empty) <= 1:
            return [call for pass_calls in non_empty for call in pass_calls]
        selected, seen_counts = list(non_empty[0]), Counter(call.signature for call in non_empty[0])
        for subsequent in non_empty[1:]:
            self._merge_subsequent_pass(subsequent, seen_counts, selected)
        return selected
    def commit_snapshot(self, seed_prefix: str = "") -> TurnOutcomeSnapshot:
        if self._committed is not None:
            return self._committed
        selected = self._reconcile_calls()
        seed = f"{seed_prefix}:{self._epoch}" if seed_prefix else f"epoch:{self._epoch}"
        calls = tuple(CanonicalToolCall(make_turn_call_id(seed, idx), c.name, c.arguments_json) for idx, c in enumerate(selected))
        usage_copy = dict(self._last_usage) if self._last_usage is not None else None
        snapshot = TurnOutcomeSnapshot(self._epoch, self._config.mode, calls, usage_copy, self._suppressed_boundary)
        self._committed, self._active_open = snapshot, False
        self.terminal_publications += 1
        return snapshot
