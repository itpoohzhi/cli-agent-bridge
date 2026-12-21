"""Старт и регистрация in-process адаптеров хаба (AGY/Zen) с откатом при отказе."""

from __future__ import annotations

from typing import Any

from core.backend_adapter import BackendAdapter

__all__ = ("start_and_register",)


def start_and_register(registry: Any, adapter: BackendAdapter) -> None:
    """Стартует адаптер и регистрирует его; при любой ошибке — shutdown и reraise."""
    try:
        if not (result := adapter.startup()).ok:
            raise RuntimeError(result.reason)
        registry.register(adapter)
    except Exception:
        adapter.shutdown()
        raise
