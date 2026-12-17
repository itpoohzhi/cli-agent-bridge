"""Shared passthrough primitives and protocols kept inside core/ to preserve DAG."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from typing import Optional, Protocol


class ClientGone(Exception):
    """Запись клиенту невозможна (отмена/обрыв): upstream закрывается, повторов нет."""


class UpstreamBodyTooLarge(Exception):
    """Тело или строка upstream превысили лимит."""


class PassthroughLimitsProtocol(Protocol):
    """Read-only структурный контракт лимитов для pure-функций ядра."""

    @property
    def max_parallel_calls(self) -> int: ...

    @property
    def max_parallel_depth(self) -> int: ...

    @property
    def invoke_normalization_enabled(self) -> bool: ...


def _join_sse_data(data: list[str]) -> Optional[str]:
    return "\n".join(data) if data else None


def _parse_sse_data_line(text: bytes) -> str:
    value = text[5:].decode("utf-8", errors="replace")
    return value[1:] if value.startswith(" ") else value


def iter_sse_events(
    readline: Callable[[int], bytes], max_line_bytes: int
) -> Iterator[tuple[bytes, Optional[str]]]:
    """SSE-события upstream: (сырые байты события, склеенный `data:` либо None)."""
    raw = bytearray()
    data: list[str] = []
    while True:
        line = readline(max_line_bytes + 1)
        if len(line) > max_line_bytes:
            raise UpstreamBodyTooLarge("sse_line")
        if not line:
            # Оборванная посреди строки (без перевода строки) запись — не событие: клиенту не уходит.
            if raw and raw.endswith(b"\n"):
                yield bytes(raw), _join_sse_data(data)
            return
        raw += line
        if len(raw) > max_line_bytes * 2:
            raise UpstreamBodyTooLarge("sse_event")
        text = line.rstrip(b"\r\n")
        if text == b"":
            yield bytes(raw), _join_sse_data(data)
            raw = bytearray()
            data = []
        elif text.startswith(b"data:"):
            data.append(_parse_sse_data_line(text))


__all__ = [
    "ClientGone",
    "PassthroughLimitsProtocol",
    "UpstreamBodyTooLarge",
    "iter_sse_events",
]


def close_sse_reader(
    stop: threading.Event, wake: Callable[[], object], thread: threading.Thread,
    join_timeout_s: float, abort: Callable[[], None],
) -> None:
    """Stop the producer and unblock socket I/O before response.close waits for its lock."""
    stop.set()
    wake()
    thread.join(timeout=join_timeout_s)
    if thread.is_alive():
        abort()
        thread.join(timeout=join_timeout_s)
