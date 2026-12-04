"""Адаптеры бэкендов хаба. Реестр видов задан В КОДЕ: конфигурация код не загружает."""

from __future__ import annotations

from adapters.droid_adapter import DroidAdapter
from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from adapters.muse_adapter import MuseAdapter
from adapters.passthrough_adapter import PassthroughAdapter
from adapters.stdio_resident_adapter import StdioResidentAdapter
from core.adapter_kinds_registry import register_adapter_kinds

ADAPTER_KINDS = {
    "droid": DroidAdapter,
    "gigachat_gopro": GigaChatGoProAdapter,
    "muse": MuseAdapter,
    "passthrough": PassthroughAdapter,
    "stdio_resident": StdioResidentAdapter,
}
register_adapter_kinds(ADAPTER_KINDS)
__all__ = [
    "ADAPTER_KINDS",
    "DroidAdapter",
    "GigaChatGoProAdapter",
    "MuseAdapter",
    "PassthroughAdapter",
    "StdioResidentAdapter",
]
