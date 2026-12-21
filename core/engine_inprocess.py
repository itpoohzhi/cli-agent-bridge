"""Старт и остановка групп in-process адаптеров хаба (AGY/Zen) с полным откатом."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence

from core.backend_adapter import AdapterRegistry, BackendAdapter

__all__ = ("register_all", "shutdown_all", "start_all")


def shutdown_all(adapters: Sequence[BackendAdapter]) -> None:
    """Shutdown всех адаптеров; вторичные ошибки подавлены, чтобы не маскировать первичную."""
    for adapter in adapters:
        with contextlib.suppress(Exception):
            adapter.shutdown()


def register_all(registry: AdapterRegistry, adapters: Sequence[BackendAdapter]) -> None:
    """Атомарная регистрация; при сбое — deregister зарегистрированных и shutdown всех."""
    registered: list[BackendAdapter] = []
    try:
        for adapter in adapters:
            registry.register(adapter)
            registered.append(adapter)
    except BaseException:
        for adapter in registered:
            registry.unregister(adapter.id)
        shutdown_all(adapters)
        raise


def start_all(adapters: Sequence[BackendAdapter]) -> None:
    """Startup всех адаптеров; при сбое любого — shutdown поднятых, первичная ошибка сохраняется."""
    started: list[BackendAdapter] = []
    try:
        for adapter in adapters:
            started.append(adapter)
            result = adapter.startup()
            if not result.ok:
                raise RuntimeError(result.reason)
    except BaseException:
        shutdown_all(started)
        raise
