"""Терминальная сверка Responses: добирает только то, чего клиент ещё не получил."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

BucketKey = tuple[str, str, int | None, int | None]
# (index, item_id, output_index, call_id, name, arguments, is_new)
CallUpdate = tuple[int, str, int | None, str, str, str, bool]

_DELTA_CHANNELS = {
    "response.output_text.delta": ("text", "content_index"),
    "response.reasoning_summary_text.delta": ("rs_sum", "summary_index"),
    "response.reasoning_text.delta": ("rs_txt", "content_index"),
    "response.function_call_arguments.delta": ("call_args", ""),
}


def _index(value: Any) -> int | None:
    """Возвращает целочисленный индекс или None."""
    return value if isinstance(value, int) else None


def _find_call(calls: Sequence[Any], item_id: str, out_idx: int | None) -> int | None:
    """Ищет вызов сначала по item_id, затем по output_index."""
    for index, call in enumerate(calls):
        if item_id and call.item_id == item_id:
            return index
    for index, call in enumerate(calls):
        if out_idx is not None and call.output_index == out_idx:
            return index
    return None


def _delta_record(kind: str, event: Mapping[str, Any]) -> tuple[BucketKey, str] | None:
    """Сопоставляет потоковую дельту с ключом элемента и части."""
    channel = _DELTA_CHANNELS.get(kind)
    delta = event.get("delta")
    if channel is None or not isinstance(delta, str):
        return None
    name, part_field = channel
    item_id = str(event.get("item_id") or "")
    out_idx = _index(event.get("output_index"))
    return (name, item_id, out_idx, _index(event.get(part_field))), delta


def _done_record(
    kind: str, event: Mapping[str, Any], calls: Sequence[Any]
) -> tuple[BucketKey, str] | None:
    """Фиксирует аргументы, которые done-событие выдаёт целиком."""
    if kind == "response.output_item.done":
        item = event.get("item")
        if not isinstance(item, Mapping) or item.get("type") != "function_call":
            return None
        item_id, args = str(item.get("id") or ""), item.get("arguments")
    elif kind == "response.function_call_arguments.done":
        item_id, args = str(event.get("item_id") or ""), event.get("arguments")
    else:
        return None
    out_idx = _index(event.get("output_index"))
    found = _find_call(calls, item_id, out_idx)
    if found is None or calls[found].streamed or not isinstance(args, str):
        return None
    return ("call_args", item_id, out_idx, None), args


def _take_prefix(
    buckets: dict[BucketKey, str],
    channel: str,
    item_id: str,
    out_idx: int | None,
    part_idx: int | None,
) -> str:
    """Забирает отправленный префикс: от точного ключа к менее точным."""
    keys: list[BucketKey] = []
    if item_id:
        keys.append((channel, item_id, out_idx, part_idx))
        keys.append((channel, item_id, None, part_idx))
        keys.append((channel, item_id, out_idx, None))
        keys.append((channel, item_id, None, None))
    keys.append((channel, "", out_idx, part_idx))
    keys.append((channel, "", out_idx, None))
    keys.append((channel, "", None, part_idx))
    keys.append((channel, "", None, None))
    for key in keys:
        if key in buckets:
            return buckets.pop(key)
    return ""


def _missing_suffix(terminal: str, emitted: str) -> str:
    """Возвращает неотправленный хвост; при расхождении текста не дублирует."""
    return terminal[len(emitted) :] if terminal.startswith(emitted) else ""


def _missing_parts(
    buckets: dict[BucketKey, str], channel: str, item: Mapping[str, Any], out_idx: int
) -> str:
    """Собирает неотправленный текст всех частей элемента для канала."""
    parts = item.get("summary" if channel == "rs_sum" else "content")
    item_id = str(item.get("id") or "")
    missing: list[str] = []
    for part_idx, part in enumerate(parts if isinstance(parts, list) else []):
        text = part.get("text") if isinstance(part, Mapping) else None
        if not isinstance(text, str):
            continue
        if channel == "text" and part.get("type") != "output_text":
            continue
        emitted = _take_prefix(buckets, channel, item_id, out_idx, part_idx)
        missing.append(_missing_suffix(text, emitted))
    return "".join(missing)


def _missing_call(
    buckets: dict[BucketKey, str],
    item: Mapping[str, Any],
    out_idx: int,
    calls: Sequence[Any],
    next_index: int,
) -> tuple[list[dict[str, Any]], CallUpdate | None]:
    """Строит недостающие дельты вызова: заголовок нового и хвост аргументов."""
    item_id = str(item.get("id") or "")
    call_id = str(item.get("call_id") or item_id)
    name = str(item.get("name") or "")
    raw_args = item.get("arguments")
    args = raw_args if isinstance(raw_args, str) else ""
    emitted = _take_prefix(buckets, "call_args", item_id, out_idx, None)
    found = _find_call(calls, item_id, out_idx)
    deltas: list[dict[str, Any]] = []
    if found is None:
        index, tail = next_index, args
        function = {"name": name, "arguments": ""}
        head = {"index": index, "id": call_id, "type": "function", "function": function}
        deltas.append({"tool_calls": [head]})
    else:
        index = found
        known = bool(emitted) or not calls[found].streamed
        tail = _missing_suffix(args, emitted) if known else ""
    if tail:
        deltas.append({"tool_calls": [{"index": index, "function": {"arguments": tail}}]})
    if not deltas:
        return [], None
    return deltas, (index, item_id, out_idx, call_id, name, args, found is None)


@dataclass(frozen=True, slots=True)
class TerminalLedger:
    """Неизменяемый журнал отправленных префиксов по элементам и частям."""

    emitted: tuple[tuple[BucketKey, str], ...] = ()

    def observe(
        self, kind: str, event: Mapping[str, Any], calls: Sequence[Any] = ()
    ) -> TerminalLedger:
        """Возвращает журнал с учётом события; без нового текста — тот же объект."""
        record = _delta_record(kind, event) or _done_record(kind, event, calls)
        if record is None or not record[1]:
            return self
        key, text = record
        buckets = dict(self.emitted)
        buckets[key] = buckets.get(key, "") + text
        return TerminalLedger(tuple(buckets.items()))

    def missing(
        self, response: Mapping[str, Any], calls: Sequence[Any]
    ) -> tuple[list[dict[str, Any]], list[CallUpdate]]:
        """Считает недостающие дельты: reasoning, затем content, затем вызовы."""
        buckets = dict(self.emitted)
        reasoning = content = ""
        call_deltas: list[dict[str, Any]] = []
        updates: list[CallUpdate] = []
        output = response.get("output")
        for out_idx, item in enumerate(output if isinstance(output, list) else []):
            kind = item.get("type") if isinstance(item, Mapping) else None
            if kind == "reasoning":
                reasoning += _missing_parts(buckets, "rs_sum", item, out_idx)
                reasoning += _missing_parts(buckets, "rs_txt", item, out_idx)
            elif kind == "message":
                content += _missing_parts(buckets, "text", item, out_idx)
            elif kind == "function_call":
                next_index = len(calls) + sum(update[-1] for update in updates)
                found, update = _missing_call(buckets, item, out_idx, calls, next_index)
                call_deltas += found
                updates += [update] if update is not None else []
        deltas: list[dict[str, Any]] = []
        if reasoning:
            deltas.append({"reasoning_content": reasoning})
        if content:
            deltas.append({"content": content})
        return deltas + call_deltas, updates


def reconcile_terminal(
    state: Any,
    response: Mapping[str, Any],
    chunk_fn: Callable[..., Any],
    call_cls: Callable[..., Any],
) -> tuple[Any, list[Any]]:
    """Применяет сверку к состоянию и возвращает его вместе с чанками."""
    deltas, updates = state.ledger.missing(response, state.calls)
    calls = list(state.calls)
    for index, item_id, out_idx, call_id, name, _args, is_new in updates:
        if is_new:
            calls.append(
                call_cls(
                    item_id=item_id,
                    output_index=out_idx,
                    call_id=call_id,
                    name=name,
                    streamed=True,
                )
            )
        else:
            calls[index] = replace(calls[index], streamed=True)
    state = replace(state, calls=tuple(calls))
    return state, [chunk_fn(state, delta) for delta in deltas]
