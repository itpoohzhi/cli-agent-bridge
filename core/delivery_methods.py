"""Единый SSOT реестра методов доставки вложений и их доказанных форматов."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Literal, cast

from core.attachment_contract import (
    KIND_DOCUMENT, KIND_IMAGE, PDF_MIME, PPTX_MIME as PPTX_MIME, TEXT_MIME,
    AttachmentBlock, AttachmentError, AttachmentSet, AttachmentSettings,
)

DOCUMENT_BLOCK_TYPES = ("document", "file", "input_file")
ATTACHMENT_BLOCK_TYPES = ("image_url", "image", "input_image", *DOCUMENT_BLOCK_TYPES)
_ACTIVE_SET: ContextVar[AttachmentSet | None] = ContextVar("active_attachment_set", default=None)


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
    default_document_formats: tuple[str, ...] = ()
    documents_mode: Literal["inline", "staged", "text_extract"] | None = None


DELIVERY_METHODS: MappingProxyType[str, DeliveryMethod] = MappingProxyType({
    "workspace-read": DeliveryMethod(
        name="workspace-read", impl_version=1, inline_wire=False, resident_inline=False,
        protocols=frozenset({"claude-stream-json", "acp", "cli"}),
        supports_documents=False,
        default_formats=("image/png",),
    ),
    "passthrough-image-url": DeliveryMethod(
        name="passthrough-image-url", impl_version=1, inline_wire=True, resident_inline=False,
        protocols=frozenset({"openai-chat", "passthrough", "anthropic-messages"}),
        supports_documents=False,
        default_formats=("image/png",),
    ),
    "msp-inline-image": DeliveryMethod(
        name="msp-inline-image", impl_version=1, inline_wire=True, resident_inline=True,
        protocols=frozenset({"msp-v1", "muse"}),
        supports_documents=False,
        default_formats=("image/png",),
    ),
    "codex-inline-image": DeliveryMethod(
        name="codex-inline-image", impl_version=1, inline_wire=True, resident_inline=True,
        protocols=frozenset({"codex-app-server-v2", "codex"}),
        supports_documents=True,
        default_formats=("image/png",),
        default_document_formats=(PDF_MIME, TEXT_MIME, PPTX_MIME),
        documents_mode="text_extract",
    ),
    "claude-inline-image": DeliveryMethod(
        name="claude-inline-image", impl_version=1, inline_wire=True, resident_inline=True,
        protocols=frozenset({"claude-stream-json"}),
        supports_documents=True,
        default_formats=("image/png", "image/jpeg", "image/gif", "image/webp"),
        default_document_formats=(PDF_MIME, TEXT_MIME),
        documents_mode="inline",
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


def resolve_document_mode(model: Mapping[str, object], fleet: Mapping[str, object]) -> str | None:
    """Общий HTTP-метод сам по себе не даёт доступа к рабочему каталогу."""
    method = _as_mapping(model.get("images")).get("method")
    record = DELIVERY_METHODS.get(method) if isinstance(method, str) else None
    if record and record.supports_documents:
        return record.documents_mode
    backend = _as_mapping(_as_mapping(fleet.get("backends")).get(str(model.get("backend", ""))))
    if backend.get("supports_staged_documents") is True:
        return "staged"
    return None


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


def probe_formats(
    model: Mapping[str, object],
    fleet: Mapping[str, object],
    kind: str = "image",
) -> frozenset[str]:
    """Ограничивает пробу без proof общими форматами каталога и метода доставки."""
    images = _as_mapping(model.get("images"))
    if images.get("status") != "probe" or images.get("proof"):
        return frozenset()
    method = images.get("method")
    record = DELIVERY_METHODS.get(method) if isinstance(method, str) else None
    if record is None:
        return frozenset()
    if kind == KIND_DOCUMENT:
        if not record.supports_documents:
            return frozenset()
        limits_key, defaults = "document_limits", record.default_document_formats
    else:
        limits_key, defaults = "image_limits", record.default_formats
    global_types = _string_list(_as_mapping(fleet.get(limits_key)).get("types"))
    return frozenset(global_types).intersection(defaults)


def has_attachments(attachment_set: AttachmentSet | None) -> bool:
    """Учитывает как активные блоки, так и маркеры истории."""
    return attachment_set is not None and bool(attachment_set.blocks or attachment_set.markers)


def attachment_route_kind(attachment_set: AttachmentSet | None, has_legacy_images: bool) -> str | None:
    """Маркеры без активных блоков используют документный маршрут при отсутствии изображений."""
    kinds = {block.kind for block in attachment_set.blocks} if attachment_set else set()
    if has_legacy_images or KIND_IMAGE in kinds:
        return "mixed" if KIND_DOCUMENT in kinds else KIND_IMAGE
    return KIND_DOCUMENT if has_attachments(attachment_set) else None


def get_active_attachment_set() -> AttachmentSet | None:
    """Возвращает набор вложений текущего потока или корутины."""
    return _ACTIVE_SET.get()


def set_active_attachment_set(attachments: AttachmentSet | None) -> None:
    """Заменяет набор вложений текущего контекста."""
    _ = _ACTIVE_SET.set(attachments)


@contextmanager
def attachment_set_scope(preserve: bool = False) -> Iterator[None]:
    """Начинает запрос с пустым набором либо наследует набор внешнего сборщика."""
    token = _ACTIVE_SET.set(_ACTIVE_SET.get() if preserve else None)
    try:
        yield
    finally:
        _ACTIVE_SET.reset(token)


def collect_inline_blocks(messages: object) -> tuple[list[Mapping[str, object]], str]:
    """Собирает вложения по порядку и отмечает любое вложение вне роли user."""
    blocks: list[Mapping[str, object]] = []
    role = "user"
    if not isinstance(messages, list):
        return blocks, role
    for item in cast(list[object], messages):
        message = _as_mapping(item)
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for value in cast(list[object], content):
            block = _as_mapping(value)
            if block.get("type") in ATTACHMENT_BLOCK_TYPES:
                blocks.append(block)
                if message.get("role") != "user":
                    role = "invalid"
    return blocks, role


def _strip_part(part: object, types: tuple[str, ...]) -> object:
    """Заменяет бинарный блок текстовым маркером, остальное не трогает."""
    if _as_mapping(part).get("type") in types:
        return {"type": "text", "text": "[attachment]"}
    return part


def strip_attachment_payloads(
    messages: Sequence[Mapping[str, object]], *, types: tuple[str, ...] = ATTACHMENT_BLOCK_TYPES,
) -> list[Mapping[str, object]]:
    """Возвращает копию сообщений без бинарных данных; вход не мутируется."""
    stripped: list[Mapping[str, object]] = []
    for message in messages:
        content = _as_mapping(message).get("content")
        if isinstance(content, list):
            parts = [_strip_part(part, types) for part in cast(list[object], content)]
            stripped.append({**message, "content": parts})
        else:
            stripped.append(message)
    return stripped


def _convert_block(
    block: AttachmentBlock,
    settings: AttachmentSettings,
    converter: Callable[[bytes, str, AttachmentSettings], AttachmentBlock],
) -> AttachmentBlock:
    """Заменяет inline-PPTX на PDF с прежней позицией; сырой PPTX не пропускает."""
    if block.mime != PPTX_MIME:
        return block
    result = converter(block.data, block.mime, settings) if block.origin == "inline" else block
    if result.mime != PDF_MIME:
        raise AttachmentError("office_conversion_failed", "Конвертер не вернул PDF")
    return replace(result, origin="converted", source_turn=block.source_turn, source_index=block.source_index)


def coerce_claude_attachments(
    attachments: AttachmentSet,
    settings: AttachmentSettings,
    converter: Callable[[bytes, str, AttachmentSettings], AttachmentBlock],
) -> AttachmentSet:
    """Приводит набор к форматам Claude и повторно проверяет общий бюджет байтов."""
    blocks = tuple(_convert_block(block, settings, converter) for block in attachments.blocks)
    total = sum(block.byte_length for block in blocks)
    if total > settings.max_total_attachment_bytes:
        raise AttachmentError("attachment_payload_too_large", "Превышен лимит вложений после конвертации")
    tokens = sum(block.token_estimate for block in blocks)
    return replace(attachments, blocks=blocks, total_bytes=total, total_tokens=tokens)


@dataclass(frozen=True, slots=True)
class InlineImagePart:
    """Данные изображения до сериализации для сборщика."""

    name: str
    mime: str
    data: bytes

    def as_dict(self) -> dict[str, str | bytes]:
        return {"name": self.name, "mime": self.mime, "data": self.data}


def to_image_part(idx: int, block: AttachmentBlock, extensions: Mapping[str, str]) -> InlineImagePart:
    """Даёт изображению имя по его порядку среди изображений запроса."""
    name = f"img-{idx}.{extensions.get(block.mime, 'bin')}"
    return InlineImagePart(name, block.mime, block.data)


def inline_image_parts(attachments: AttachmentSet, extensions: Mapping[str, str]) -> list[Mapping[str, str | bytes]]:
    """Строит image-dict только для изображений; документы остаются в активном наборе."""
    images = enumerate((block for block in attachments.blocks if block.kind == KIND_IMAGE), 1)
    return [to_image_part(idx, block, extensions).as_dict() for idx, block in images]
