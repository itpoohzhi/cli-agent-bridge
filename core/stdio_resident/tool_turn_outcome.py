"""Outcome normalization and live SSE bridging for stdio-resident tool turns."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import cast

from core.backend_routing_models import ToolCall, ToolFunction, TranscriptItem, TurnEvent, TurnResult
from core.live_invoke_policy import live_invoke_normalization_enabled
from core.resident_history import build_assistant_transcript_item
from core.stdio_resident.cross_item_guard import emit_xml_tag_dropped, evaluate_cross_item_guard
from core.stdio_resident.disconnect_guard import raise_client_disconnected
from core.stdio_resident.sampling_guard import pin_turn_ledger_config, read_suppress_custom_tool_policy
from core.stdio_resident.tool_pass import BridgeTurnConfig, ItemXmlFramer, ToolPassError, ToolPassLedger
from core.tool_emulation import StreamNormalizer
from core.tool_emulation import sanitize_tool_call  # pyright: ignore[reportUnknownVariableType]
from core.tool_json_repair_policy import read_tool_json_repair_enabled_ssot
from core.tool_mode import NormalizerModeSpec, NormalizerSinks, ToolMode, resolve_tool_mode
from core.tool_post_call_policy import PostCallPolicy
from core.turn_usage import TurnUsage
from core.turn_usage_result import make_turn_result

logger = logging.getLogger(__name__)


def mint_turn_call_id(turn_seed: str, index: int) -> str:
    """Mint deterministic OpenAI-style call_<24 hex> identifier for a turn call."""
    digest = hashlib.sha256(f"{turn_seed}:{index}".encode("utf-8")).hexdigest()[:24]
    return f"call_{digest}"


def tool_call_to_dict(call: ToolCall | Mapping[str, object]) -> dict[str, object]:
    """Normalize a ToolCall or mapping into a canonical OpenAI function-call dict."""
    if isinstance(call, ToolCall):
        call_id, name, args = call.id, call.function.name, call.function.arguments
    else:
        fn_raw = call.get("function")
        fn: Mapping[str, object] = cast(Mapping[str, object], fn_raw) if isinstance(fn_raw, Mapping) else {}
        call_id = str(call.get("id") or "")
        name = str(fn.get("name") or call.get("name") or "")
        if (raw_args := fn.get("arguments")) is None and "arguments" in call:
            raw_args = call.get("arguments")
        args = raw_args if isinstance(raw_args, str) else json.dumps({} if raw_args is None else raw_args, ensure_ascii=False)
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}


def build_committed_assistant_item(text: str, tool_calls: Sequence[ToolCall | Mapping[str, object]] | None = None) -> TranscriptItem | None:
    """Build a TranscriptItem representing the final committed assistant turn."""
    return build_assistant_transcript_item(text, [tool_call_to_dict(call) for call in (tool_calls or ())])


def use_legacy_suppression_policy(env: Mapping[str, str] | None = None) -> bool:
    """Read the independent suppression rollback switch for each new profile."""
    return read_suppress_custom_tool_policy(env) == "legacy"


@dataclass(frozen=True, slots=True)
class TurnOutcomeSnapshot:
    """One finalized result for response events, JSON, and resident history."""

    result: TurnResult
    committed_assistant_item: TranscriptItem | None
    usage: TurnUsage | None
    pass_boundaries: tuple[bool, ...]
    shadow_mismatch: bool = False


class LiveToolStreamBridge:
    """Single owner of live tool/text stream normalization and final turn outcome."""

    def __init__(self, *, emulate_tools: bool, sse_writer: Callable[[str, str], object] | None, tool_schemas: Mapping[str, object] | None = None,
                 tool_choice: object = None, turn_seed: str | None = None, config: BridgeTurnConfig | None = None) -> None:
        self._init_state(emulate_tools=emulate_tools, sse_writer=sse_writer, tool_schemas=tool_schemas, turn_seed=turn_seed, config=config)
        if emulate_tools:
            policy = PostCallPolicy(json_repair_enabled=read_tool_json_repair_enabled_ssot())
            self._init_normalizer(tool_schemas=tool_schemas, tool_choice=tool_choice, post_call_policy=policy)

    @classmethod
    def from_policy(cls, *, emulate_tools: bool, sse_writer: Callable[[str, str], object] | None,
                    post_call_policy: PostCallPolicy, tool_schemas: Mapping[str, object] | None = None,
                    tool_choice: object = None, config: BridgeTurnConfig | None = None) -> LiveToolStreamBridge:
        """Build a bridge with an explicit policy snapshot without reading hub SSOT."""
        bridge = cls.__new__(cls)
        bridge._init_state(emulate_tools=emulate_tools, sse_writer=sse_writer, tool_schemas=tool_schemas, turn_seed=None, config=config)
        if emulate_tools:
            bridge._init_normalizer(tool_schemas=tool_schemas, tool_choice=tool_choice, post_call_policy=post_call_policy)
        return bridge

    def _init_state(self, *, emulate_tools: bool, sse_writer: Callable[[str, str], object] | None, tool_schemas: Mapping[str, object] | None,
                    turn_seed: str | None, config: BridgeTurnConfig | None = None) -> None:
        cfg = self._turn_config = config if config is not None else pin_turn_ledger_config()
        self._snapshot: TurnOutcomeSnapshot | None = None
        self._finalized_result: TurnResult | None = None
        self._structural_calls: list[dict[str, object]] = []
        self._pass_boundaries: list[bool] = []
        self._usage: TurnUsage | None = None
        self._current_item_id: str = ""
        self._item_seq: dict[str, int] = {}
        self._first_item_id: str = ""
        self._multiple_items_seen: bool = False
        self._shadow_failed: bool = False
        self._saw_item_close = self._saw_invoke_tag = self._saw_tool_call_tag = self._saw_post_close_content = self._xml_drop_emitted = False
        self._invoke_tail: str = ""
        self._tc_tail: str = ""
        ledger_on = emulate_tools and cfg.mode in {"shadow", "active"}
        self._framer: ItemXmlFramer | None = ItemXmlFramer(max_item_bytes=cfg.max_item_bytes, max_open_items=cfg.max_open_items) if ledger_on else None
        self._pass_ledger: ToolPassLedger | None = ToolPassLedger(cfg) if ledger_on else None
        if self._pass_ledger is not None:
            self._pass_ledger.start(1)
        self._turn_seed = turn_seed or secrets.token_hex(16)
        self._emitted_content: list[str] = []
        self._emitted_reasoning: list[str] = []
        self._writer = sse_writer
        self._tool_schemas = dict(tool_schemas) if tool_schemas else None
        self._normalizer: StreamNormalizer | None = None

    def _init_normalizer(self, *, tool_schemas: Mapping[str, object] | None, tool_choice: object, post_call_policy: PostCallPolicy) -> None:
        mode = resolve_tool_mode(tool_schemas or {"_": {}}, tool_choice)
        mode = ToolMode.EMULATE if mode is ToolMode.OFF else mode
        sinks = NormalizerSinks(on_content=lambda text: self._emit("content", text), on_reasoning=lambda text: self._emit("reasoning", text))
        self._normalizer = StreamNormalizer.for_mode(NormalizerModeSpec(mode), sinks=sinks, strict_live=True, tool_schemas=self._tool_schemas)
        self._normalizer.configure_invoke_envelopes(live_invoke_normalization_enabled())
        self._normalizer.configure_post_call_policy(post_call_policy)

    def configure_turn_seed(self, seed: str) -> LiveToolStreamBridge:
        if seed:
            self._turn_seed = seed
        return self
    def configure_post_call_policy(self, policy: PostCallPolicy) -> None:
        if self._normalizer is not None:
            self._normalizer.configure_post_call_policy(policy)
    def turn_ledger_mode(self) -> str:
        return self._turn_config.mode
    def last_snapshot(self) -> TurnOutcomeSnapshot | None:
        return self._snapshot
    def _track_item(self, item_id: str) -> None:
        if item_id and item_id != "_default":
            self._first_item_id = self._first_item_id or item_id
            self._multiple_items_seen = self._multiple_items_seen or item_id != self._first_item_id
    def set_current_item_id(self, item_id: str) -> None:
        if item_id:
            self._current_item_id = item_id
            self._track_item(item_id)
    def close_item(self, item_id: str) -> None:
        if self._current_item_id == item_id:
            self._current_item_id = ""
        if self._framer is not None and item_id:
            self._saw_item_close = True
            self._saw_post_close_content |= self._framer.close_item(item_id)
    def record_pass_boundary(self, *, suppressed: bool) -> None:
        if self._pass_ledger is not None:
            self._pass_ledger.mark_pass_boundary(suppressed=suppressed)
            if self._pass_boundaries[-1:] != [suppressed]:
                self._pass_boundaries.append(suppressed)
    def _emit(self, kind: str, text: str) -> None:
        if not text:
            return
        (self._emitted_content if kind == "content" else self._emitted_reasoning).append(text)
        if self._writer is not None and self._writer(kind, text) is False:
            raise_client_disconnected("client_disconnected: sse_writer returned False")

    def on_sse_event(self, kind: str, chunk: str, *, item_id: str = "") -> bool:
        if not chunk or kind not in {"content", "reasoning"}:
            return True
        if kind == "content":
            self._saw_post_close_content |= self._saw_item_close
            combined = self._invoke_tail + chunk
            self._saw_invoke_tag = self._saw_invoke_tag or "<invoke" in combined
            self._invoke_tail = combined[-6:]
            combined_tc = self._tc_tail + chunk
            self._saw_tool_call_tag = self._saw_tool_call_tag or "<tool_call" in combined_tc
            self._tc_tail = combined_tc[-10:]
            self._track_item(eff_id := item_id or self._current_item_id or "_default")
            if self._framer is not None and self._pass_ledger is not None:
                try:
                    for parsed in self._framer.feed(eff_id, chunk):
                        seq = self._item_seq[eff_id] = self._item_seq.get(eff_id, 0) + 1
                        self._pass_ledger.record_call(1, eff_id, seq, parsed)
                except ToolPassError as exc:
                    if self._turn_config.mode != "shadow":
                        raise
                    logger.warning("turn_ledger_shadow_error: %s", exc.code)
                    self._shadow_failed, self._framer, self._saw_post_close_content = True, None, True
        if self._normalizer is None:
            self._emit(kind, chunk)
        elif kind == "reasoning":
            self._normalizer.feed_thinking(chunk)
        else:
            self._normalizer.feed_text(chunk)
        return True
    def on_delta_tool_calls(self, tool_calls: Sequence[Mapping[str, object]]) -> None:
        self._structural_calls.extend(dict(call) for call in tool_calls)

    def _flush_normalizer(self, valid_structural_calls: Sequence[ToolCall]) -> None:
        if self._normalizer is None:
            return
        if valid_structural_calls:
            pending = cast(list[object] | None, getattr(self._normalizer, "_pending_content", None))
            if isinstance(pending, list) and pending and (preamble := "".join(str(piece) for piece in pending)).strip():
                self._emit("reasoning", preamble)
            self._normalizer.suppress_tail()
            return
        self._normalizer.finish()

    def _normalize_raw_calls(self, raw_calls: Sequence[Mapping[str, object]]) -> list[ToolCall]:
        final_calls: list[ToolCall] = []
        seen_ids: set[str] = set()
        is_active = self._turn_config.mode == "active"
        for raw_idx, raw_call in enumerate(raw_calls):
            fn = cast(Mapping[str, object], tool_call_to_dict(raw_call)["function"])
            name = str(fn["name"])
            if not name.strip():
                continue
            entry = ToolCall(index=raw_idx, id=mint_turn_call_id(self._turn_seed, raw_idx), function=ToolFunction(name=name, arguments=str(fn["arguments"])))
            sanitized = cast(list[ToolCall], sanitize_tool_call(entry, self._tool_schemas)) if self._tool_schemas else [entry]
            for item in sanitized:
                out_idx = len(final_calls)
                call_id = mint_turn_call_id(self._turn_seed, out_idx) if is_active or not item.id.startswith("call_") or item.id in seen_ids else item.id
                seen_ids.add(call_id)
                final_calls.append(replace(item, index=out_idx, id=call_id))
        return final_calls
    def _cross_item_tc_blocked(self, *, emit: bool = False) -> bool:
        saw_tc = self._saw_tool_call_tag or (self._framer is not None and self._framer.saw_open_tag)
        fallback_n = len(self._normalizer.tool_calls) if self._normalizer is not None else 0
        decision = evaluate_cross_item_guard(strict_guard=self._turn_config.strict_cross_item_guard, saw_item_close=self._saw_item_close, multiple_items_seen=self._multiple_items_seen, saw_post_close_content=self._saw_post_close_content, saw_tc=saw_tc, has_fallback_candidates=fallback_n > 0)
        if emit and decision.blocked and decision.drop_reason is not None and not self._xml_drop_emitted:
            self._xml_drop_emitted = True
            emit_xml_tag_dropped(logger, drop_reason=decision.drop_reason, strict_guard=self._turn_config.strict_cross_item_guard, multiple_items_seen=self._multiple_items_seen, saw_post_close_content=self._saw_post_close_content, turn_seed=self._turn_seed[:8], candidate_count=fallback_n)
        return decision.blocked
    def _resolve_fallback_calls(self, *, is_active: bool) -> list[ToolCall]:
        if is_active and self._pass_ledger is not None:
            snap = self._pass_ledger.commit_snapshot(self._turn_seed)
            if snap.calls:
                return self._normalize_raw_calls([c.to_openai_dict() for c in snap.calls])
            if self._cross_item_tc_blocked(emit=True):
                return []
        return self._normalize_raw_calls(cast(Sequence[Mapping[str, object]], self._normalizer.tool_calls)) if self._normalizer is not None else []

    def _check_shadow_mismatch(self, final_calls: Sequence[ToolCall]) -> bool:
        if self._shadow_failed:
            return True
        if self._pass_ledger is None:
            return False
        try:
            shadow_snap = self._pass_ledger.commit_snapshot(self._turn_seed)
        except ToolPassError:
            return True
        active_calls: list[ToolCall]
        if shadow_snap.calls:
            active_calls = self._normalize_raw_calls([c.to_openai_dict() for c in shadow_snap.calls])
        elif self._cross_item_tc_blocked(emit=False):
            active_calls = []
        elif self._saw_invoke_tag:
            return False
        else:
            active_calls = list(final_calls)
        active_pairs = [(c.function.name, c.function.arguments) for c in active_calls]
        final_pairs = [(c.function.name, c.function.arguments) for c in final_calls]
        if mismatch := active_pairs != final_pairs:
            logger.info("turn_ledger_shadow_mismatch: seed=%s shadow=%d final=%d", self._turn_seed[:8], len(active_pairs), len(final_pairs))
        return mismatch

    def finalize(self, *, raw_text: str = "", raw_reasoning: str = "", usage: TurnUsage | None = None,
                 structural_calls: Sequence[Mapping[str, object]] | None = None, total_credits: float | None = None) -> TurnResult:
        if self._finalized_result is not None:
            return self._finalized_result
        is_active, is_shadow = self._turn_config.mode == "active", self._turn_config.mode == "shadow"
        if structural_calls:
            if is_active:
                self._structural_calls.clear()  # The final structural view supersedes live deltas.
            self.on_delta_tool_calls(structural_calls)
        self._flush_normalizer(final_calls := self._normalize_raw_calls(self._structural_calls))
        final_calls = final_calls or self._resolve_fallback_calls(is_active=is_active)
        shadow_mismatch = self._check_shadow_mismatch(final_calls) if is_shadow else False
        final_reasoning = "".join(self._emitted_reasoning) or raw_reasoning
        content = "".join(self._emitted_content)
        final_text = (content if is_active else "") if final_calls else (content or raw_text)
        events: list[TurnEvent] = [TurnEvent("reasoning", final_reasoning)] if final_reasoning else []
        if final_text:
            events.append(TurnEvent("content", final_text))
        events.extend(TurnEvent("tool_call", call) for call in final_calls)
        if is_active:
            self._usage = usage = usage if usage is not None else self._usage
        extra: dict[str, object] = {} if total_credits is None else {"total_credits": total_credits}
        result = replace(make_turn_result(final_text, final_reasoning, usage, **extra), tool_calls=tuple(final_calls), events=tuple(events))
        if is_active or is_shadow:
            item = build_committed_assistant_item(result.text, result.tool_calls)
            self._snapshot = TurnOutcomeSnapshot(result, item, usage, tuple(self._pass_boundaries), shadow_mismatch=shadow_mismatch)
        self._finalized_result = result
        return result
    def committed_assistant_item(self, result: TurnResult) -> TranscriptItem | None:
        snapshot = self._snapshot
        if snapshot is not None and snapshot.result is result:
            return snapshot.committed_assistant_item
        return build_committed_assistant_item(result.text, result.tool_calls)
