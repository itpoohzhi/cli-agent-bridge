"""Общие квоты, single-flight auth и независимый от SSE учёт usage."""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast, final, override

from core.backend_adapter import AllowEntry
from core.gopro_credentials import GoProCredentials
from core.gopro_limits import GoProLimits
from core.gopro_token_manager import GigaChatTokenManager, resolve_ca_file


@final
class _SharedSlots(threading.Semaphore):
    """Стабильный объект квоты; уменьшение cap действует и на старые транспорты."""

    def __init__(self, cap: int) -> None:
        super().__init__(cap)
        self._condition = threading.Condition()
        self._cap, self._active = cap, int()

    def tighten(self, cap: int) -> None:
        with self._condition:
            self._cap = min(self._cap, cap)

    @override
    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        if not blocking and timeout is not None:
            raise ValueError("can't specify timeout for non-blocking acquire")
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while self._active >= self._cap:
                remaining = None if deadline is None else deadline - time.monotonic()
                if not blocking or (remaining is not None and remaining <= 0):
                    return False
                _ = self._condition.wait(remaining)
            self._active += 1
            return True

    __enter__ = acquire

    @override
    def release(self, n: int = 1) -> None:
        if n < 1:
            raise ValueError("n must be one or more")
        with self._condition:
            self._active -= n
            self._condition.notify_all()


_LOCK = threading.Lock()
_SLOTS: dict[str, _SharedSlots] = {}
_TOKENS: dict[tuple[str, str, str | None], GigaChatTokenManager] = {}


def shared_slots(group: str, cap: int) -> threading.Semaphore:
    """Возвращает общий gate группы с минимальным объявленным потолком."""
    if cap <= 0:
        raise ValueError("gopro_max_concurrent_invalid")
    if not group:
        return threading.Semaphore(cap)
    with _LOCK:
        if group not in _SLOTS:
            _SLOTS[group] = _SharedSlots(cap)
        slots = _SLOTS[group]
        slots.tighten(cap)
        return slots


def shared_token_manager(credentials: GoProCredentials, limits: GoProLimits,
                         ca_file: str | None = None) -> GigaChatTokenManager:
    """Один менеджер на origin, источник credentials и CA-политику."""
    env_path = os.environ.get(limits.env_file_env) or limits.default_env_file
    ca = resolve_ca_file(ca_file, limits)
    key = (credentials.base_url, str(Path(env_path).expanduser().resolve()), ca)
    with _LOCK:
        if key not in _TOKENS:
            _TOKENS[key] = GigaChatTokenManager(credentials, limits, ca_file=ca)
        return _TOKENS[key]


def reset_shared_registries() -> None:
    """Сброс только для изолированных тестов без активных запросов."""
    with _LOCK:
        _SLOTS.clear()
        _TOKENS.clear()


def report_sink_usage(sink: object, usage: dict[str, object] | None) -> None:
    """Доставляет usage внутреннему handler независимо от клиентского include_usage."""
    handler = cast("object", getattr(sink, "_handler", None))
    callback = cast("object", getattr(handler, "_telemetry_usage", None))
    if usage is not None and callable(callback):
        cast("Callable[[dict[str, object]], None]", callback)(dict(usage))


def thinking_disabled_effort(body: Mapping[str, object]) -> str | None:
    """Распознаёт явное отключение thinking без догадок о прочих значениях."""
    raw = body.get("thinking")
    if isinstance(raw, Mapping):
        kind = cast("Mapping[object, object]", raw).get("type")
        if isinstance(kind, str) and kind.strip().lower() == "disabled":
            return "off"
    return None


def mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("gopro_mapping_required")
    return cast("Mapping[str, object]", value)


def positive(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= int():
        raise ValueError("gopro_limit_invalid")
    return value


def allow_dict(entry: AllowEntry) -> Mapping[str, object]:
    return {"scheme": entry.scheme, "host": entry.host, "port": entry.port, "path_prefix": entry.path_prefix}
