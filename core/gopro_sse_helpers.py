"""Чистые вспомогательные операции SSE и скользящее чтение."""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator

from core.gopro_errors import GoProUpstreamError, map_transport_failure
from core.gopro_limits import GoProLimits
from core.gopro_sse_messages import (
    as_int as _integer, as_list as _list, as_mapping as _mapping, as_text as _text,
)


def iter_gopro_chunks(
    read_chunk: Callable[[int, float], bytes], limits: GoProLimits, *,
    idle_timeout_s: float, clock: Callable[[], float] = time.monotonic,
) -> Iterator[bytes]:
    """Обновляет idle на каждом чтении, соблюдая общий safety cap из SSOT."""
    if idle_timeout_s <= float():
        raise ValueError("idle_timeout_s must be positive")
    started = clock()
    while True:
        remaining = limits.safety_cap_s - (clock() - started)
        try:
            if remaining <= float():
                raise TimeoutError("Upstream SSE safety cap exceeded")
            chunk = read_chunk(limits.read_chunk_bytes, min(idle_timeout_s, remaining))
        except TimeoutError as error:
            raise GoProUpstreamError(map_transport_failure(error)) from error
        if not chunk:
            return
        yield chunk


def tool_deltas(raw: object, next_index: int) -> tuple[list[object], int]:
    """Назначает сквозные индексы, сохраняя явные индексы фрагментов."""
    tools: list[object] = []
    for item in _list(raw):
        if (call := _mapping(item)) is None:
            continue
        fn = _mapping(call.get("function")) or call
        args = fn.get("arguments")
        args_text = args if isinstance(args, str) else "" if args is None else json.dumps(args, ensure_ascii=False)
        idx = _integer(call.get("index"))
        idx = next_index if idx is None else idx
        next_index = max(next_index, idx + int(True))
        name, call_id = _text(fn.get("name")), _text(call.get("id"))
        function: dict[str, object] = {"arguments": args_text}
        entry: dict[str, object] = {"index": idx, "function": function}
        if name or call_id:
            entry.update({"id": call_id, "type": "function"})
            function["name"] = name
        tools.append(entry)
    return tools, next_index

