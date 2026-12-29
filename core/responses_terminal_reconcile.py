"""Сверка терминального ``response.output`` с уже отправленными SSE-дельтами."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

_CallUpdate = tuple[int, str, int | None, str, str, str, bool]
_REASONING = ("response.reasoning_text.delta", "response.reasoning_summary_text.delta")


def _joined(parts: Any, kind: str | None = None) -> str:
    """Склеивает текст частей; ``kind`` ограничивает их тип."""
    texts: list[str] = []
    if isinstance(parts, Sequence) and not isinstance(parts, (str, bytes)):
        for p in parts:
            if isinstance(p, Mapping) and (kind is None or p.get("type") == kind):
                text = p.get("text")
                if isinstance(text, str):
                    texts.append(text)
    return "".join(texts)


def _find_call(calls: Sequence[Any], item_id: str, out_idx: int) -> int | None:
    """Ищет известный вызов по item_id, затем по output_index."""
    by_id = [i for i, c in enumerate(calls) if item_id and item_id == c.item_id]
    by_index = [i for i, c in enumerate(calls) if out_idx == c.output_index]
    return next(iter(by_id or by_index), None)


def _call_deltas(
    items: Sequence[tuple[int, Mapping[str, Any]]], calls: Sequence[Any]
) -> tuple[list[dict[str, Any]], list[_CallUpdate]]:
    """Строит недостающие дельты tool_calls и обновления списка вызовов."""
    deltas: list[dict[str, Any]] = []
    updates: list[_CallUpdate] = []
    new_count = 0
    for out_idx, item in items:
        if item.get("type") != "function_call":
            continue
        item_id, raw = str(item.get("id") or ""), item.get("arguments")
        found = _find_call(calls, item_id, out_idx)
        if found is not None and calls[found].streamed:
            continue
        index = len(calls) + new_count if found is None else found
        call_id = str(item.get("call_id") or f"call_{index}")
        name = str(item.get("name") or "")
        args = raw if isinstance(raw, str) else ""
        if found is None:
            new_count += 1
            args = str(raw or "")
            function = {"name": name, "arguments": ""}
            head = {"index": index, "id": call_id, "type": "function", "function": function}
            deltas.append({"tool_calls": [head]})
        if args:
            tail = {"index": index, "function": {"arguments": args}}
            deltas.append({"tool_calls": [tail]})
        updates.append((index, item_id, out_idx, call_id, name, args, found is None))
    return deltas, updates


@dataclass(frozen=True, slots=True)
class TerminalLedger:
    """Журнал каналов, по которым клиент уже получил непустые дельты."""

    seen_text: bool = False
    seen_reasoning: bool = False

    def observe(self, kind: str, event: Mapping[str, Any]) -> TerminalLedger:
        """Отмечает канал непустой дельты; иначе возвращает тот же журнал."""
        delta = event.get("delta")
        if not isinstance(delta, str) or not delta:
            return self
        if kind == "response.output_text.delta" and not self.seen_text:
            return replace(self, seen_text=True)
        if kind in _REASONING and not self.seen_reasoning:
            return replace(self, seen_reasoning=True)
        return self

    def missing(
        self, response: Mapping[str, Any], calls: Sequence[Any]
    ) -> tuple[list[dict[str, Any]], list[_CallUpdate]]:
        """Возвращает дельты, которых не было в потоке, и обновления вызовов."""
        output = response.get("output") or []
        items = [(i, item) for i, item in enumerate(output) if isinstance(item, Mapping)]
        reasoning = content = ""
        for _, item in items:
            if item.get("type") == "reasoning":
                reasoning += _joined(item.get("summary")) + _joined(item.get("content"))
            elif item.get("type") == "message":
                content += _joined(item.get("content"), "output_text")
        deltas: list[dict[str, Any]] = []
        if reasoning and not self.seen_reasoning and not self.seen_text:
            deltas.append({"reasoning_content": reasoning})
        if content and not self.seen_text:
            deltas.append({"content": content})
        call_deltas, updates = _call_deltas(items, calls)
        return [*deltas, *call_deltas], updates


def reconcile_terminal(
    state: Any,
    response: Mapping[str, Any],
    chunk_fn: Callable[[Any, dict[str, Any]], dict[str, Any]],
    call_cls: type[Any],
) -> tuple[Any, list[dict[str, Any]]]:
    """Дополняет состояние и чанки данными, пришедшими только в терминале."""
    deltas, updates = state.ledger.missing(response, state.calls)
    calls = list(state.calls)
    for index, item_id, out_idx, call_id, name, _args, is_new in updates:
        if is_new:
            calls.append(call_cls(item_id, out_idx, call_id, name, streamed=True))
        else:
            calls[index] = replace(calls[index], streamed=True)
    state = replace(state, calls=tuple(calls))
    return state, [chunk_fn(state, delta) for delta in deltas]
