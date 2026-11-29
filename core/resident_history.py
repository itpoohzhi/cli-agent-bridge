from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Sequence
from collections import OrderedDict
from dataclasses import dataclass, fields, replace
from typing import cast

from core.backend_routing_models import TranscriptItem
from core.canonical_hash import CANON_VERSION, canonical_text, domain_hash
from core.hash_dual_run import (
    is_canon_hash_dual_run_enabled,
    is_canon_hash_enforce_enabled,
)
from core.resident_canonical import _fail_if
from core.resident_turn_envelope import ResidentTurnEnvelope, is_warm_delta_integrity_enabled
from core.session_plane.capabilities import effective_capabilities
from core.session_plane.zc_env_guard import is_zero_canon_keyed_resident_enabled
from core.stdio_resident.types import SlotBinding
from core.subbridge_zero_canon import is_zero_canon_profile
from core.tool_emulation import _render_message


@dataclass(frozen=True, slots=True)
class CommittedSessionState:
    slot_id: str
    generation: int
    principal_hash: str
    backend_id: str
    env_digest: str
    system_digest: str
    tool_fingerprint: str
    model: str
    effort: str
    cwd_norm: str
    review_profile: str
    item_digests: tuple[str, ...]
    canonical_digests: tuple[str, ...] = ()
    integrity_enabled: bool = False
    canon_version: str = ""
    canon_v1_digests: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HistoryPlan:
    action: str
    prompt_to_send: str
    requires_slot_reset: bool
    next_state: CommittedSessionState | None
    ephemeral_slot: bool
    reason: str
    logical_context_reset: bool = False


_TOOL_CALL_OPEN = "<tool_call>"
_TOOL_CALL_CLOSE = "</tool_call>"
_JSON_DECODER = json.JSONDecoder()


def _sorted_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _canonical_arguments(raw: object) -> object:
    parsed: object = raw
    if isinstance(raw, str):
        try:
            parsed = cast(object, json.loads(raw.strip()))
        except (ValueError, RecursionError):
            return raw
    if not isinstance(parsed, dict):
        return raw
    try:
        return _sorted_json(parsed)
    except RecursionError:
        return raw


def _canonical_call(call: object) -> object:
    if not isinstance(call, dict):
        return call
    clone = dict(cast(dict[str, object], call))
    function = clone.get("function")
    if isinstance(function, dict):
        function = dict(cast(dict[str, object], function))
        if "arguments" in function:
            function["arguments"] = _canonical_arguments(function["arguments"])
        clone["function"] = function
    if "arguments" in clone:
        clone["arguments"] = _canonical_arguments(clone["arguments"])
    return clone


def _canonical_payload(payload: object, *, use_canon_v1: bool = False) -> str | None:
    arguments = cast(dict[str, object], payload).get("arguments") if isinstance(payload, dict) else None
    if not isinstance(arguments, dict):
        return None
    errs: tuple[type[Exception], ...] = (ValueError, TypeError, RecursionError) if use_canon_v1 else (RecursionError,)
    try:
        encoded = canonical_text(arguments) if use_canon_v1 else _sorted_json(arguments)
        cast(dict[str, object], payload)["arguments"] = cast(object, json.loads(encoded))
        return json.dumps(payload, ensure_ascii=False)
    except errs:
        return None


def _parse_tool_call_at(text: str, start: int, *, use_canon_v1: bool = False) -> tuple[str, int] | None:
    """JSON-aware разбор тела `<tool_call>` с позиции `start`: (канонический блок, конец) либо `None`."""
    while start < len(text) and text[start].isspace():
        start += 1
    try:
        payload, end = cast(tuple[object, int], _JSON_DECODER.raw_decode(text, start))
    except (ValueError, RecursionError):
        return None
    while end < len(text) and text[end].isspace():
        end += 1
    if not text.startswith(_TOOL_CALL_CLOSE, end):
        return None
    body = _canonical_payload(payload, use_canon_v1=use_canon_v1)
    return None if body is None else (f"{_TOOL_CALL_OPEN}{body}{_TOOL_CALL_CLOSE}", end + len(_TOOL_CALL_CLOSE))


def _canonicalize_tool_calls_text(text: str, *, use_canon_v1: bool = False) -> str:
    """Канонизирует `arguments` во всех неэкранированных `<tool_call>{json}</tool_call>`; чужой текст не трогает."""
    out: list[str] = []
    pos = 0
    while (idx := text.find(_TOOL_CALL_OPEN, pos)) != -1:
        parsed = None if text[idx - 1 : idx] == "\\" else _parse_tool_call_at(text, idx + len(_TOOL_CALL_OPEN), use_canon_v1=use_canon_v1)
        if parsed is None:
            out.append(text[pos : idx + len(_TOOL_CALL_OPEN)])
            pos = idx + len(_TOOL_CALL_OPEN)
        else:
            out.append(text[pos:idx])
            out.append(parsed[0])
            pos = parsed[1]
    out.append(text[pos:])
    return "".join(out)


def _canonical_item_digest(item: TranscriptItem) -> str:
    """Digest входящего assistant-item, инвариантный к порядку ключей `arguments`."""
    if item.role == "assistant":
        canon = _canonicalize_tool_calls_text(item.text)
        if canon != item.text:
            return hashlib.sha256(f"[assistant]\n{canon}".encode("utf-8")).hexdigest()
    return item.digest


def _canon_v1_item_digest(item: TranscriptItem) -> str:
    """`canon-bridge/v1` domain digest одного элемента транскрипта."""
    text = _canonicalize_tool_calls_text(item.text, use_canon_v1=True) if item.role == "assistant" else item.text
    return domain_hash(
        "resident_history_item",
        {"role": item.role, "origin_role": item.origin_role, "text": text},
    )


def build_assistant_transcript_item(text: str, tool_calls: list[dict[str, object]] | None = None) -> TranscriptItem | None:
    calls: Sequence[object] = tool_calls if tool_calls else []
    if calls and is_warm_delta_integrity_enabled():
        calls = [_canonical_call(call) for call in calls]
    rendered = _render_message({"role": "assistant", "content": text, "tool_calls": list(calls)})
    item: TranscriptItem | None = None
    if rendered:
        digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        item = TranscriptItem("assistant", rendered.removeprefix("[assistant]\n"), digest)
    return item


def _render_delta_item(item: TranscriptItem, bare_tool_results: bool) -> str:
    bare = bare_tool_results and item.origin_role == "tool"
    return item.text if bare or item.role not in ("user", "assistant") else f"[{item.role}]\n{item.text}"


def render_delta_prompt(items: tuple[TranscriptItem, ...]) -> str:
    bare_tool_results = is_warm_delta_integrity_enabled()
    return "\n\n".join(_render_delta_item(item, bare_tool_results) for item in items)


def _compute_v1_digests(items: tuple[TranscriptItem, ...]) -> tuple[str, tuple[str, ...]]:
    use_enforce = is_canon_hash_enforce_enabled()
    if not (use_enforce or is_canon_hash_dual_run_enabled()):
        return "", ()
    try:
        return CANON_VERSION, tuple(_canon_v1_item_digest(item) for item in items)
    except (ValueError, TypeError, RecursionError):
        if use_enforce:
            raise
        return "", ()


def _base_state(envelope: ResidentTurnEnvelope) -> CommittedSessionState:
    items = envelope.rpc.items if envelope.rpc else ()
    canon_ver, canon_v1 = _compute_v1_digests(items)
    return CommittedSessionState(
        "",
        0,
        envelope.identity.principal_hash,
        envelope.backend_id,
        envelope.env_digest,
        envelope.system_digest,
        envelope.tool_contract_fingerprint,
        envelope.model,
        envelope.effort,
        envelope.cwd_norm,
        envelope.review_profile,
        tuple(item.digest for item in items),
        tuple(_canonical_item_digest(item) for item in items),
        is_warm_delta_integrity_enabled(),
        canon_ver,
        canon_v1,
    )


def _headers(state: CommittedSessionState) -> tuple[str, ...]:
    return (
        state.principal_hash,
        state.backend_id,
        state.env_digest,
        state.system_digest,
        state.tool_fingerprint,
        state.model,
        state.effort,
        state.cwd_norm,
        state.review_profile,
    )


def _plan(action: str, prompt: str, next_state: CommittedSessionState | None, flags: tuple[bool, bool, str]) -> HistoryPlan:
    reset, ephemeral, reason = flags
    return HistoryPlan(action, prompt, reset, next_state, ephemeral, reason)


_THREAD_ONLY_HEADER_FIELDS = frozenset({"system_digest", "tool_fingerprint"})
_TRANSCRIPT_RUNTIME_FIELDS = frozenset({
    "slot_id",
    "generation",
    "item_digests",
    "canonical_digests",
    "integrity_enabled",
    "canon_version",
    "canon_v1_digests",
})


def _only_thread_headers_changed(committed: CommittedSessionState, next_base: CommittedSessionState) -> bool:
    """Fail-closed field-diff: любое иное (в т.ч. будущее) изменённое поле -> нужен новый OS-процесс."""
    changed = {
        f.name for f in fields(CommittedSessionState)
        if f.name not in _TRANSCRIPT_RUNTIME_FIELDS and getattr(committed, f.name) != getattr(next_base, f.name)
    }
    return bool(changed) and changed <= _THREAD_ONLY_HEADER_FIELDS


def _logical_reset_allowed(envelope: ResidentTurnEnvelope) -> bool:
    """Keyed Zero-Canon + драйвер умеет чистый `thread/start` на тёплом PID (kill-switch OFF → всегда False)."""
    if envelope.identity.ephemeral or not is_zero_canon_profile(envelope.review_profile):
        return False
    if not is_zero_canon_keyed_resident_enabled():
        return False
    proto = str(getattr(envelope, "protocol", "") or envelope.backend_id)
    runtime_hash = str(getattr(envelope, "runtime_binary_hash", "") or getattr(envelope, "binary_sha256", "") or "")
    certified_hash = str(getattr(envelope, "certified_binary_hash", "") or "")
    if certified_hash and certified_hash != runtime_hash:
        return False
    return effective_capabilities(proto, runtime_binary_hash=runtime_hash).supports_logical_context_reset


def _logical_reset_plan(envelope: ResidentTurnEnvelope, next_base: CommittedSessionState, reason: str) -> HistoryPlan:
    return HistoryPlan("rebase", envelope.full_prompt, False, next_base, False, reason, True)


def _committed_rebase_reason(
    committed: CommittedSessionState | None,
    envelope: ResidentTurnEnvelope,
    next_base: CommittedSessionState,
) -> str:
    reason = ""
    if committed:
        if _headers(committed) != _headers(next_base):
            reason = "header_changed"
        elif any((not envelope.rpc, not bool(getattr(envelope.rpc, "runnable", False)))):
            reason = "non_runnable_transcript"
    return reason


def _plan_ephemeral_or_images(committed: CommittedSessionState | None, envelope: ResidentTurnEnvelope, slot_bound: SlotBinding | None) -> HistoryPlan | None:
    images_present = bool(envelope.images)
    result: HistoryPlan | None = None
    if envelope.identity.ephemeral:
        gen = getattr(slot_bound, "generation", 0)
        reset = any((bool(committed), bool(gen)))
        fallback = envelope.identity.degradation_reason if envelope.identity.degradation_reason else "ephemeral"
        reason = "ephemeral_and_images" if images_present else fallback
        result = _plan("ephemeral", envelope.full_prompt, None, (reset, True, reason))
    elif images_present:
        result = _plan("rebase", envelope.full_prompt, None, (True, True, "images_present"))
    return result


def _has_aligned_canon_v1(state: CommittedSessionState) -> bool:
    return state.canon_version == CANON_VERSION and bool(state.item_digests) and len(state.canon_v1_digests) == len(state.item_digests)


def _legacy_warm_digests(committed: CommittedSessionState, next_base: CommittedSessionState) -> tuple[tuple[str, ...], tuple[str, ...]]:
    use_canon = (next_base.integrity_enabled or committed.integrity_enabled) and bool(committed.canonical_digests)
    return (next_base.canonical_digests, committed.canonical_digests) if use_canon else (next_base.item_digests, committed.item_digests)


def _select_warm_digests(committed: CommittedSessionState, next_base: CommittedSessionState) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if not is_canon_hash_enforce_enabled():
        return _legacy_warm_digests(committed, next_base)
    c_ok, n_ok = _has_aligned_canon_v1(committed), _has_aligned_canon_v1(next_base)
    if (committed.canon_v1_digests and not c_ok) or (next_base.canon_v1_digests and not n_ok):
        return (), ()
    if c_ok and n_ok:
        return next_base.canon_v1_digests, committed.canon_v1_digests
    if not committed.canon_version and not committed.canon_v1_digests:
        return _legacy_warm_digests(committed, next_base)
    return (), ()


def _plan_warm(committed: CommittedSessionState | None, envelope: ResidentTurnEnvelope, next_base: CommittedSessionState, slot_bound: SlotBinding) -> HistoryPlan:
    c_bind = (committed.slot_id, committed.generation) if committed else None
    result: HistoryPlan
    if any((not committed, (slot_bound.slot_id, slot_bound.generation) != c_bind)):
        result = _plan("rebase", envelope.full_prompt, next_base, (True, False, "warm_slot_binding_mismatch"))
    else:
        c_state = cast(CommittedSessionState, committed)
        count = len(c_state.item_digests)
        incoming, known = _select_warm_digests(c_state, next_base)
        delta_items = envelope.rpc.items[count:] if envelope.rpc else ()
        extends = all((bool(known), len(incoming) > count, incoming[:count] == known))
        has_assistant = any(not bool({item.role} - {"assistant"}) for item in delta_items)
        if _logical_reset_allowed(envelope):
            # Zero-Canon: каждый ход — чистый thread/start на тёплом PID; delta в новый тред потерял бы контекст.
            reason = "history_extended_fresh_thread" if all((extends, not has_assistant)) else "history_diverged_logical_reset"
            result = _logical_reset_plan(envelope, next_base, reason)
        elif all((extends, not has_assistant)):
            result = _plan("delta", render_delta_prompt(delta_items), next_base, (False, False, "history_extended"))
        else:
            result = _plan("rebase", envelope.full_prompt, next_base, (True, False, "history_diverged"))
    return result


def plan_history_transition(
    committed: CommittedSessionState | None,
    envelope: ResidentTurnEnvelope,
    slot_bound: SlotBinding | None = None,
) -> HistoryPlan:
    result = _plan_ephemeral_or_images(committed, envelope, slot_bound)
    if not result:
        next_base = _base_state(envelope)
        rebase_reason = _committed_rebase_reason(committed, envelope, next_base)
        thread_only = committed is not None and _only_thread_headers_changed(committed, next_base)
        if rebase_reason == "header_changed" and thread_only and _logical_reset_allowed(envelope):
            result = _logical_reset_plan(envelope, next_base, "history_diverged_logical_reset")
        elif rebase_reason:
            result = _plan("rebase", envelope.full_prompt, next_base, (True, False, rebase_reason))
        elif not bool(getattr(slot_bound, "generation", 0)):
            action = "rebase" if committed else "cold_bootstrap"
            result = _plan(action, envelope.full_prompt, next_base, (bool(committed), False, action))
        else:
            result = _plan_warm(committed, envelope, next_base, cast(SlotBinding, slot_bound))
    return result


def _next_canon_v1(
    state: CommittedSessionState, item: TranscriptItem | None, keep: int | None = None
) -> tuple[str, tuple[str, ...]]:
    if state.canon_version != CANON_VERSION or len(state.canon_v1_digests) != len(state.item_digests):
        return "", ()
    if item is None:
        return CANON_VERSION, state.canon_v1_digests
    try:
        digest = _canon_v1_item_digest(item)
    except (ValueError, TypeError, RecursionError):
        if is_canon_hash_enforce_enabled():
            raise
        return "", ()
    return CANON_VERSION, state.canon_v1_digests[:keep] + (digest,)


class ResidentHistoryTracker:
    def __init__(self, max_entries: int = 16) -> None:
        _fail_if(max_entries < 1, ValueError("max_entries must be positive"))
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._states: OrderedDict[str, CommittedSessionState] = OrderedDict()
        self._pin_counts: dict[str, int] = {}
        self._has_assistant: dict[str, bool] = {}

    def pin(self, key: str) -> None:
        with self._lock:
            self._pin_counts[key] = self._pin_counts.get(key, 0) + 1

    def unpin(self, key: str) -> None:
        with self._lock:
            count = self._pin_counts.get(key, 0)
            if not bool({count} & {0, 1}):
                self._pin_counts[key] = count - 1
            else:
                self._pin_counts.pop(key, None)

    def get(self, key: str) -> CommittedSessionState | None:
        with self._lock:
            state = self._states.get(key)
            if state:
                self._states.move_to_end(key)
            return state

    def invalidate(self, key: str, expected_slot_id: str | None = None) -> CommittedSessionState | None:
        with self._lock:
            state = self._states.get(key)
            sid = getattr(state, "slot_id", None)
            mismatch = all((not isinstance(expected_slot_id, type(None)), bool(state), sid != expected_slot_id))
            pop = all((bool(state), not mismatch))
            res = self._states.pop(key) if pop else None
            if pop:
                _ = self._has_assistant.pop(key, None)
            return res

    def _evict_locked(self) -> list[tuple[str, SlotBinding]]:
        evicted: list[tuple[str, SlotBinding]] = []
        while len(self._states) > self._max_entries:
            candidate = next((k for k in self._states if not self._pin_counts.get(k, 0)), None)
            if not candidate:
                break
            state = self._states.pop(candidate)
            _ = self._has_assistant.pop(candidate, None)
            evicted.append((candidate, SlotBinding(state.slot_id, state.generation)))
        return evicted

    def commit(
        self,
        key: str,
        plan: HistoryPlan,
        slot_binding: SlotBinding,
        assistant_item: TranscriptItem | None = None,
    ) -> list[tuple[str, SlotBinding]]:
        with self._lock:
            state = plan.next_state
            evicted: list[tuple[str, SlotBinding]] = []
            if state:
                extra = (assistant_item.digest,) if assistant_item else ()
                canon_extra = (_canonical_item_digest(assistant_item),) if assistant_item else ()
                v1_ver, v1_digests = _next_canon_v1(state, assistant_item)
                digests = state.item_digests + extra
                if digests:
                    self._states[key] = replace(
                        state,
                        slot_id=slot_binding.slot_id,
                        generation=slot_binding.generation,
                        item_digests=digests,
                        canonical_digests=state.canonical_digests + canon_extra,
                        canon_version=v1_ver,
                        canon_v1_digests=v1_digests,
                    )
                    self._has_assistant[key] = bool(assistant_item)
                    self._states.move_to_end(key)
                    evicted = self._evict_locked()
            return evicted

    def rebind_assistant_item(
        self,
        key: str,
        slot_binding: SlotBinding,
        assistant_item: TranscriptItem,
    ) -> bool:
        with self._lock:
            state = self._states.get(key)
            if state is None or (state.slot_id, state.generation) != (slot_binding.slot_id, slot_binding.generation):
                return False
            replace_last = bool(self._has_assistant.get(key)) and bool(state.item_digests)
            keep = -1 if replace_last else None
            v1_ver, v1_digests = _next_canon_v1(state, assistant_item, keep)
            self._states[key] = replace(
                state,
                item_digests=state.item_digests[:keep] + (assistant_item.digest,),
                canonical_digests=state.canonical_digests[:keep] + (_canonical_item_digest(assistant_item),),
                canon_version=v1_ver,
                canon_v1_digests=v1_digests,
            )
            self._has_assistant[key] = True
            self._states.move_to_end(key)
            return True
