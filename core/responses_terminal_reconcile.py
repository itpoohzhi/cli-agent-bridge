"""Терминальная сверка Responses: добирает только то, чего клиент ещё не получил."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

BucketKey = tuple[str, str, int | None, int | None]
Entry = tuple[BucketKey, str]
# (item_id, output_index, part_index, text)
Target = tuple[str, int, int | None, str]
# (index, item_id, output_index, call_id, name, arguments, is_new)
CallUpdate = tuple[int, str, int | None, str, str, str, bool]

_DELTA_CHANNELS = {
    "response.output_text.delta": ("text", "content_index"),
    "response.reasoning_summary_text.delta": ("rs_sum", "summary_index"),
    "response.reasoning_text.delta": ("rs_txt", "content_index"),
    "response.function_call_arguments.delta": ("call_args", ""),
}
_TERMINAL_FIELDS = {
    "rs_sum": ("reasoning", "summary"),
    "rs_txt": ("reasoning", "content"),
    "text": ("message", "content"),
    "call_args": ("function_call", "arguments"),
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


def _delta_record(kind: str, event: Mapping[str, Any]) -> Entry | None:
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
) -> Entry | None:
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


def _targets(output: Sequence[Any], channel: str) -> list[Target]:
    """Собирает терминальные тексты канала по всем элементам output."""
    kind, field = _TERMINAL_FIELDS[channel]
    targets: list[Target] = []
    for out_idx, item in enumerate(output):
        if not isinstance(item, Mapping) or item.get("type") != kind:
            continue
        item_id, value = str(item.get("id") or ""), item.get(field)
        if channel == "call_args":
            args = value if isinstance(value, str) else ""
            targets.append((item_id, out_idx, None, args))
            continue
        for part_idx, part in enumerate(value if isinstance(value, list) else []):
            if not isinstance(part, Mapping):
                continue
            text = part.get("text")
            if not isinstance(text, str):
                continue
            if channel != "text" or part.get("type") == "output_text":
                targets.append((item_id, out_idx, part_idx, text))
    return targets


def _channel_entries(emitted: Sequence[Entry], channel: str) -> list[Entry]:
    """Отдаёт записи канала; пустой item_id берёт у соседей по output_index потока."""
    entries = [entry for entry in emitted if entry[0][0] == channel]
    owners: dict[int | None, str] = {
        key[2]: key[1] for key, _ in entries if key[1] and key[2] is not None
    }
    return [
        ((channel, item_id or owners.get(out_idx, ""), out_idx, part_idx), text)
        for (_, item_id, out_idx, part_idx), text in entries
    ]


def _candidates(key: BucketKey, targets: Sequence[Target]) -> tuple[int, ...]:
    """Находит цели записи по первому сработавшему правилу: от точного к общему."""
    _, item_id, out_idx, part_idx = key
    every = set(range(len(targets)))
    item = {i for i in every if item_id and targets[i][0] == item_id}
    out = {i for i in every if targets[i][1] == out_idx}
    part = {i for i in every if targets[i][2] == part_idx}
    rules = [item & out & part, item & part, out & part]
    if part_idx is None:
        rules += [item, out]
    if not item_id and out_idx is None:
        rules.append(every if part_idx is None else part)
    return next((tuple(sorted(hits)) for hits in rules if hits), ())


def _consume(tails: list[str | None], hits: tuple[int, ...], buffer: str) -> None:
    """Вычитает буфер из целей по порядку; при расхождении глушит остаток (None)."""
    for position, index in enumerate(hits):
        if not buffer:
            return
        tail = tails[index]
        if tail is None or not (buffer.startswith(tail) or tail.startswith(buffer)):
            for rest in hits[position:]:
                tails[rest] = None
            return
        tails[index] = tail[len(buffer) :]
        buffer = buffer[len(tail) :]


def _channel_tails(
    emitted: Sequence[Entry], channel: str, output: Sequence[Any]
) -> list[tuple[Target, str]]:
    """Считает неотправленный хвост каждой цели; неоднозначные цели не добирает."""
    targets = _targets(output, channel)
    exact, blocked = set[int](), set[int]()
    buffers: dict[tuple[int, ...], str] = {}
    orphan = False
    for key, text in _channel_entries(emitted, channel):
        hits = _candidates(key, targets)
        exact.update(i for i in hits if targets[i][:3] == key[1:])
        if not hits:
            orphan = True
        elif len(hits) == 1 or key[3] is None:
            buffers[hits] = buffers.get(hits, "") + text
        else:
            blocked.update(hits)
    if orphan:
        blocked.update(i for i in range(len(targets)) if i not in exact)
    tails = [None if i in blocked else t[3] for i, t in enumerate(targets)]
    # Однозначные записи вычитаются раньше общих буферов.
    for hits in sorted(buffers, key=len):
        _consume(tails, hits, buffers[hits])
    return [(target, tail or "") for target, tail in zip(targets, tails)]


def _missing_call(
    item: Mapping[str, Any], target: Target, tail: str, calls: Sequence[Any], fresh: int
) -> tuple[list[dict[str, Any]], CallUpdate | None]:
    """Строит недостающие дельты вызова: заголовок нового и хвост аргументов."""
    item_id, out_idx, _, args = target
    call_id = str(item.get("call_id") or item_id)
    name = str(item.get("name") or "")
    found = _find_call(calls, item_id, out_idx)
    index = fresh if found is None else found
    deltas: list[dict[str, Any]] = []
    if found is None:
        function = {"name": name, "arguments": ""}
        head = {"index": index, "id": call_id, "type": "function", "function": function}
        deltas.append({"tool_calls": [head]})
    elif calls[found].streamed and tail == args:
        # Аргументы уже уходили клиенту, но журнал их не знает: не дублируем.
        tail = ""
    if tail:
        deltas.append({"tool_calls": [{"index": index, "function": {"arguments": tail}}]})
    if not deltas:
        return [], None
    return deltas, (index, item_id, out_idx, call_id, name, args, found is None)


@dataclass(frozen=True, slots=True)
class TerminalLedger:
    """Неизменяемый журнал отправленных фрагментов в порядке поступления."""

    emitted: tuple[Entry, ...] = ()

    def observe(
        self, kind: str, event: Mapping[str, Any], calls: Sequence[Any] = ()
    ) -> TerminalLedger:
        """Возвращает журнал с учётом события; без нового текста — тот же объект."""
        record = _delta_record(kind, event) or _done_record(kind, event, calls)
        if record is None or not record[1]:
            return self
        key, text = record
        if self.emitted and self.emitted[-1][0] == key:
            merged = (key, self.emitted[-1][1] + text)
            return TerminalLedger((*self.emitted[:-1], merged))
        return TerminalLedger((*self.emitted, record))

    def missing(
        self, response: Mapping[str, Any], calls: Sequence[Any]
    ) -> tuple[list[dict[str, Any]], list[CallUpdate]]:
        """Считает недостающие дельты: reasoning, затем content, затем вызовы."""
        output = response.get("output")
        items: list[Any] = output if isinstance(output, list) else []
        tails = {ch: _channel_tails(self.emitted, ch, items) for ch in _TERMINAL_FIELDS}
        reasoning = sorted(tails["rs_sum"] + tails["rs_txt"], key=lambda pair: pair[0][1])
        deltas: list[dict[str, Any]] = []
        for name, pairs in (("reasoning_content", reasoning), ("content", tails["text"])):
            text = "".join(tail for _, tail in pairs)
            if text:
                deltas.append({name: text})
        updates: list[CallUpdate] = []
        for target, tail in tails["call_args"]:
            fresh = len(calls) + sum(update[-1] for update in updates)
            found, update = _missing_call(items[target[1]], target, tail, calls, fresh)
            deltas += found
            updates += [update] if update is not None else []
        return deltas, updates


def reconcile_terminal(
    state: Any,
    response: Mapping[str, Any],
    chunk_fn: Callable[..., Any],
    call_cls: Callable[..., Any],
) -> tuple[Any, list[Any]]:
    """Применяет сверку к состоянию и возвращает его вместе с чанками."""
    # Дельту аргументов без известного вызова автомат клиенту не передаёт,
    # поэтому такая запись журнала не считается доставленной.
    streamed = [call for call in state.calls if call.streamed]
    delivered = tuple(
        (key, text)
        for key, text in state.ledger.emitted
        if key[0] != "call_args" or _find_call(streamed, key[1], key[2]) is not None
    )
    deltas, updates = TerminalLedger(delivered).missing(response, state.calls)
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
