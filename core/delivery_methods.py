"""Единый SSOT реестра методов доставки вложений и их доказанных форматов."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast


@dataclass(frozen=True, slots=True)
class DeliveryMethod:
    """Неизменяемое описание возможностей метода доставки."""

    name: str
    impl_version: int
    inline_wire: bool
    resident_inline: bool
    protocols: frozenset[str]
    supports_documents: bool
    default_formats: tuple[str, ...]


DELIVERY_METHODS: MappingProxyType[str, DeliveryMethod] = MappingProxyType({
    "workspace-read": DeliveryMethod(
        name="workspace-read",
        impl_version=1,
        inline_wire=False,
        resident_inline=False,
        protocols=frozenset({"claude-stream-json", "acp", "cli"}),
        supports_documents=False,
        default_formats=("image/png",),
    ),
    "passthrough-image-url": DeliveryMethod(
        name="passthrough-image-url",
        impl_version=1,
        inline_wire=True,
        resident_inline=False,
        protocols=frozenset({"openai-chat", "passthrough", "anthropic-messages"}),
        supports_documents=False,
        default_formats=("image/png",),
    ),
    "msp-inline-image": DeliveryMethod(
        name="msp-inline-image",
        impl_version=1,
        inline_wire=True,
        resident_inline=True,
        protocols=frozenset({"msp-v1", "muse"}),
        supports_documents=False,
        default_formats=("image/png",),
    ),
    "codex-inline-image": DeliveryMethod(
        name="codex-inline-image",
        impl_version=1,
        inline_wire=True,
        resident_inline=True,
        protocols=frozenset({"codex-app-server-v2", "codex"}),
        supports_documents=False,
        default_formats=("image/png",),
    ),
    "claude-inline-image": DeliveryMethod(
        name="claude-inline-image",
        impl_version=1,
        inline_wire=True,
        resident_inline=True,
        protocols=frozenset({"claude-stream-json"}),
        supports_documents=True,
        default_formats=("image/png", "image/jpeg", "image/gif", "image/webp"),
    ),
})

IMPLEMENTED_METHODS: MappingProxyType[str, int] = MappingProxyType({
    name: method.impl_version for name, method in DELIVERY_METHODS.items()
})
INLINE_IMAGE_METHODS: frozenset[str] = frozenset(
    method.name for method in DELIVERY_METHODS.values() if method.inline_wire
)
RESIDENT_INLINE_METHODS: frozenset[str] = frozenset(
    method.name for method in DELIVERY_METHODS.values() if method.resident_inline
)
FLAT_PROOF_METHODS: tuple[str, ...] = (
    "passthrough-image-url",
    "msp-inline-image",
    "codex-inline-image",
    "claude-inline-image",
)


def is_inline_method(method: object) -> bool:
    """Проверяет, что метод известен и требует inline-провода."""
    return isinstance(method, str) and method in INLINE_IMAGE_METHODS


def is_method_compatible(method: str, protocol: str) -> bool:
    """Проверяет совместимость зарегистрированного метода с протоколом."""
    record = DELIVERY_METHODS.get(method)
    return record is not None and protocol in record.protocols


def _as_mapping(value: object) -> Mapping[str, object]:
    """Возвращает Mapping только для уже проверенного объекта."""
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


def _string_list(value: object) -> tuple[str, ...]:
    """Читает непустой список или кортеж строк без скрытого приведения."""
    if not isinstance(value, (list, tuple)):
        return ()
    items = cast(list[object] | tuple[object, ...], value)
    if not all(isinstance(item, str) for item in items):
        return ()
    return tuple(cast(list[str] | tuple[str, ...], value))


def required_proof_types(fleet: Mapping[str, object]) -> tuple[str, ...]:
    """Возвращает обязательные proof-типы fleet либо безопасный image/png."""
    limits = _as_mapping(fleet.get("image_limits"))
    configured = _string_list(limits.get("required_proof_types"))
    return configured or ("image/png",)


def effective_formats(
    model: Mapping[str, object],
    fleet: Mapping[str, object],
    kind: str = "image",
) -> frozenset[str]:
    """Пересекает глобальный allowlist и proof.formats подтверждённого маршрута."""
    limits_key = "document_limits" if kind == "document" else "image_limits"
    images = _as_mapping(model.get("images"))
    global_types = _string_list(_as_mapping(fleet.get(limits_key)).get("types"))
    method = images.get("method")
    record = DELIVERY_METHODS.get(method) if isinstance(method, str) else None
    if record is None or (kind == "document" and not record.supports_documents):
        return frozenset()
    if images.get("status") != "confirmed":
        return frozenset()
    proof = _as_mapping(images.get("proof"))
    return frozenset(global_types) & frozenset(_string_list(proof.get("formats")))
