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
    """Регистрация всех адаптеров; при сбое — shutdown всех, первичная ошибка сохраняется."""
    try:
        for adapter in adapters:
            registry.register(adapter)
    except BaseException:
        shutdown_all(adapters)
        raise


def start_all(adapters: Sequence[BackendAdapter]) -> None:
    """Startup всех адаптеров; при сбое любого — shutdown поднятых, первичная ошибка сохраняется."""
    started: list[BackendAdapter] = []
    try:
        for adapter in adapters:
            result = adapter.startup()
            started.append(adapter)
            if not result.ok:
                raise RuntimeError(result.reason)
    except BaseException:
        shutdown_all(started)
        raise
