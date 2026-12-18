"""Чистый хелпер маршрута перезагрузки каталога моделей для одиночного адаптера.

Не импортирует `adapters.*` статически: адаптер обнаруживается структурно
через `SupportsModelReload`, поэтому цикл зависимостей исключён.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import Final, Protocol, cast, runtime_checkable

from core.backend_adapter import BackendAdapter

__all__ = (
    "RELOAD_PATHS",
    "SupportsModelReload",
    "load_in_process_zen_adapter",
    "resolve_reload_handler",
    "single_adapter_server_version",
)

RELOAD_PATHS: Final[frozenset[str]] = frozenset({"/v1/models/reload", "/models/reload"})


@runtime_checkable
class SupportsModelReload(Protocol):
    """Адаптер, умеющий перечитывать каталог моделей без рестарта."""

    def reload_models(self) -> dict[str, object]: ...


def resolve_reload_handler(adapter: object) -> Callable[[], dict[str, object]] | None:
    """Возвращает `reload_models` адаптера либо `None`, если контракт не поддержан."""
    if isinstance(adapter, SupportsModelReload):
        return adapter.reload_models
    return None


def single_adapter_server_version(adapter_kind: str) -> str:
    """Значение `server_version` одиночного шлюза по виду адаптера."""
    return "opencode-zen-bridge/1.0" if adapter_kind == "opencode-zen" else "agy-bridge/1.0"


def load_in_process_zen_adapter(factory: Callable[[], BackendAdapter] | None) -> BackendAdapter:
    """Загружает Zen только после разрешения kill-switch владельцем runtime."""
    if factory is None:
        factory = cast(Callable[[], BackendAdapter], getattr(importlib.import_module("adapters.zen_adapter"), "ZenAdapter"))
    return factory()
