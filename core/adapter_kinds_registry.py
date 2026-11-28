"""DI-реестр видов адаптеров (`ADAPTER_KINDS`) без обратных импортов `core -> adapters`."""

from __future__ import annotations

import importlib
import threading
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

_BOOTSTRAP_MODULE = "adapters"


class AdapterKindsNotRegisteredError(LookupError):
    """Реестр видов адаптеров ещё не зарегистрирован в ядре."""


class AdapterKindsRegistry:
    """Потокобезопасный DI-реестр видов адаптеров (ADR 0002: код из конфига не грузится)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kinds: Mapping[str, Any] | None = None
        self._loader: Callable[[], Mapping[str, Any]] | None = None

    def register(self, kinds: Mapping[str, Any]) -> Mapping[str, Any]:
        frozen: Mapping[str, Any] = MappingProxyType(dict(kinds))
        with self._lock:
            self._kinds = frozen
        return frozen

    def register_loader(self, loader: Callable[[], Mapping[str, Any]]) -> None:
        with self._lock:
            self._loader = loader

    def clear(self) -> None:
        with self._lock:
            self._kinds = None
            self._loader = None

    def is_registered(self) -> bool:
        with self._lock:
            return self._kinds is not None

    def get(self, *, allow_bootstrap: bool = True) -> Mapping[str, Any]:
        with self._lock:
            if self._kinds is not None:
                return self._kinds
            loader = self._loader
        if loader is not None:
            return self.register(loader())
        if allow_bootstrap:
            importlib.import_module(_BOOTSTRAP_MODULE)
            with self._lock:
                if self._kinds is not None:
                    return self._kinds
        raise AdapterKindsNotRegisteredError("adapter_kinds_not_registered")


_REGISTRY = AdapterKindsRegistry()


def register_adapter_kinds(kinds: Mapping[str, Any]) -> Mapping[str, Any]:
    """Регистрирует словарь видов адаптеров и возвращает его неизменяемый снимок."""
    return _REGISTRY.register(kinds)


def register_adapter_kinds_loader(loader: Callable[[], Mapping[str, Any]]) -> None:
    """Регистрирует ленивый DI-загрузчик словаря видов адаптеров."""
    _REGISTRY.register_loader(loader)


def get_adapter_kinds(*, allow_bootstrap: bool = True) -> Mapping[str, Any]:
    """Возвращает зарегистрированный словарь видов адаптеров."""
    return _REGISTRY.get(allow_bootstrap=allow_bootstrap)


def clear_adapter_kinds() -> None:
    """Сбрасывает реестр видов адаптеров (для изолированных тестов)."""
    _REGISTRY.clear()


def is_adapter_kinds_registered() -> bool:
    """Возвращает True, если словарь видов адаптеров уже зарегистрирован."""
    return _REGISTRY.is_registered()


__all__ = [
    "AdapterKindsNotRegisteredError",
    "AdapterKindsRegistry",
    "clear_adapter_kinds",
    "get_adapter_kinds",
    "is_adapter_kinds_registered",
    "register_adapter_kinds",
    "register_adapter_kinds_loader",
]
