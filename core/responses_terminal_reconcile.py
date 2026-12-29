"""Сверка терминального Responses-события по журналу фактически отправленных чанков.

Инвариант: TerminalLedger восстанавливает ТОЛЬКО не начатые каналы (content,
reasoning_content) и отсутствующие/не стримившие аргументы function_call по
фактически отправленным чанкам (observe_chunks); начатый канал не досылается.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

_ChunkFn = Callable[[Any, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class TerminalLedger:
    """Журнал каналов, по которым уже ушли непустые Chat-дельты."""

    seen_text: bool = False
    seen_reasoning: bool = False

    def observe_chunks(self, chunks: Sequence[Any]) -> TerminalLedger:
        seen_text, seen_reasoning = self.seen_text, self.seen_reasoning
        for chunk in chunks:
            choices = chunk.get("choices") if isinstance(chunk, Mapping) else None
            first = choices[0] if isinstance(choices, list) and choices else None
            delta = first.get("delta") if isinstance(first, Mapping) else None
            if not isinstance(delta, Mapping):
                continue
            if isinstance(delta.get("content"), str) and delta["content"]:
                seen_text = True
            if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
                seen_reasoning = True
        if (seen_text, seen_reasoning) == (self.seen_text, self.seen_reasoning):
            return self
        return TerminalLedger(seen_text=seen_text, seen_reasoning=seen_reasoning)


def _match_calls(items: Sequence[tuple[int, Mapping[str, Any]]], calls: Sequence[Any]) -> dict[int, int]:
    matched: dict[int, int] = {}
    claimed: set[int] = set()
    for out_idx, item in items:
        item_id = str(item.get("id") or "")
        hit = next((i for i, c in enumerate(calls) if item_id and i not in claimed and c.item_id == item_id), None)
        if hit is not None:
            matched[out_idx] = hit
            claimed.add(hit)
    for out_idx, item in items:
        if out_idx in matched:
            continue
        item_id = str(item.get("id") or "")
        hit = next((i for i, c in enumerate(calls) if i not in claimed and c.output_index == out_idx and not (item_id and c.item_id and item_id != c.item_id)), None)
        if hit is not None:
            matched[out_idx] = hit
            claimed.add(hit)
    return matched


def _collect_text(output: Sequence[Any]) -> tuple[str, str]:
    reasoning: list[str] = []
    texts: list[str] = []
    for item in output:
        if not isinstance(item, Mapping):
            continue
        kind = item.get("type")
        if kind == "reasoning":
            s, c = item.get("summary"), item.get("content")
            parts = [*(s if isinstance(s, list) else ()), *(c if isinstance(c, list) else ())]
            reasoning.extend(t for p in parts if isinstance(p, Mapping) and isinstance((t := p.get("text")), str))
        elif kind == "message" and isinstance((parts := item.get("content")), list):
            texts.extend(t for p in parts if isinstance(p, Mapping) and p.get("type") == "output_text" and isinstance((t := p.get("text")), str))
    return "".join(reasoning), "".join(texts)


def _reconcile_calls(state: Any, fn_items: Sequence[tuple[int, Mapping[str, Any]]], chunk_fn: _ChunkFn, call_cls: Callable[..., Any]) -> tuple[Any, list[dict[str, Any]]]:
    calls, matched, chunks, changed = list(state.calls), _match_calls(fn_items, state.calls), list[dict[str, Any]](), False
    for out_idx, item in fn_items:
        args = raw if isinstance((raw := item.get("arguments")), str) else ""
        call_idx = matched.get(out_idx)
        if call_idx is None:
            call_idx = len(calls)
            call_id = str(item.get("call_id") or item.get("id") or f"call_{call_idx}")
            name = str(item.get("name") or "")
            calls.append(call_cls(item_id=str(item.get("id") or ""), output_index=out_idx, call_id=call_id, name=name, streamed=True))
            chunks.append(chunk_fn(state, {"tool_calls": [{"index": call_idx, "id": call_id, "type": "function", "function": {"name": name, "arguments": ""}}]}))
        elif not calls[call_idx].streamed:
            calls[call_idx] = replace(calls[call_idx], streamed=True)
        else:
            continue
        changed = True
        if args:
            chunks.append(chunk_fn(state, {"tool_calls": [{"index": call_idx, "function": {"arguments": args}}]}))
    return (replace(state, calls=tuple(calls)) if changed else state), chunks


def reconcile_terminal(state: Any, response: Mapping[str, Any], chunk_fn: _ChunkFn, call_cls: Callable[..., Any]) -> tuple[Any, list[dict[str, Any]]]:
    """Досылает не начатые каналы и не стримившие аргументы function_call."""
    raw_output = response.get("output")
    if not isinstance(raw_output, list) or not raw_output:
        return state, []
    chunks: list[dict[str, Any]] = []
    reasoning, content = _collect_text(raw_output)
    if reasoning and not state.ledger.seen_reasoning:
        chunks.append(chunk_fn(state, {"reasoning_content": reasoning}))
    if content and not state.ledger.seen_text:
        chunks.append(chunk_fn(state, {"content": content}))
    fn_items = [(i, it) for i, it in enumerate(raw_output) if isinstance(it, Mapping) and it.get("type") == "function_call"]
    if fn_items:
        state, call_chunks = _reconcile_calls(state, fn_items, chunk_fn, call_cls)
        chunks.extend(call_chunks)
    return state, chunks
