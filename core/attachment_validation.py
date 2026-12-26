"""Атомарная валидация вложений одного сообщения без внешнего I/O."""

from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Sequence
from dataclasses import replace

from core.attachment_container import inspect_ooxml_container
from core.attachment_contract import (
    ERR_OFFICE_DISABLED,
    ERR_OFFICE_FORMAT,
    PDF_MIME,
    PPTX_MIME,
    TEXT_MIME,
    AttachmentBlock,
    AttachmentError,
    AttachmentSet,
    AttachmentSettings,
    make_attachment_error as _error,
)
from core.attachment_image import validate_image_bytes
from core.attachment_ingress_parser import DISABLED_OFFICE_MIMES, AttachmentSourceBlock
from core.attachment_pdf import inspect_pdf_bytes

__all__ = ("validate_attachment_set",)


def _invalid(message: str) -> AttachmentError:
    return _error("attachment_invalid_structure", message)


def _too_large() -> AttachmentError:
    return _error("attachment_payload_too_large", "Превышен лимит вложений")


def _decode(source: AttachmentSourceBlock, limit: int, remaining: int) -> bytes:
    """Ограничивает аллокацию до декодирования, сверяет фактические байты после."""
    payload = source.payload
    if source.is_text:
        if len(payload) > min(limit, remaining):
            raise _too_large()
        try:
            data = payload.encode("utf-8")
        except UnicodeEncodeError as error:
            raise _invalid("Некорректный текст UTF-8") from error
    else:
        upper = (len(payload) * 3) // 4
        padding = int(payload.endswith("=")) + int(payload.endswith("=="))
        effective = upper - padding
        if effective > min(limit, remaining):
            raise _too_large()
        try:
            data = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError) as error:
            raise _invalid("Некорректная строка base64") from error
    if len(data) > min(limit, remaining):
        raise _too_large()
    return data


def _check_document(mime: str, settings: AttachmentSettings) -> None:
    if mime in DISABLED_OFFICE_MIMES:
        raise _error(ERR_OFFICE_FORMAT, "Формат Office не включён")
    if mime not in settings.allowed_document_types:
        raise _error("attachment_type_not_allowed", "Тип документа запрещён")
    if mime == PPTX_MIME:
        if not settings.office_enabled:
            raise _error(ERR_OFFICE_DISABLED, "Конвертер Office выключен")
    elif not settings.documents_enabled or mime not in (PDF_MIME, TEXT_MIME):
        raise _error("attachment_type_not_allowed", "Тип документа отключён")


def _inspect(block: AttachmentBlock, settings: AttachmentSettings) -> AttachmentBlock:
    if block.kind == "image":
        img = validate_image_bytes(block.data, block.mime, settings)
        return replace(
            block, width=img.width, height=img.height, token_estimate=img.token_estimate
        )
    if block.mime == PPTX_MIME:
        inspect_ooxml_container(block.data, block.mime, settings)
        return block
    if block.mime == PDF_MIME:
        pdf = inspect_pdf_bytes(block.data, settings)
        return replace(
            block, page_count=pdf.page_count, token_estimate=pdf.token_estimate
        )
    try:
        block.data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise _invalid("Документ не является текстом UTF-8") from error
    return replace(block, token_estimate=max(1, block.byte_length // 4))


def _read_block(
    source: AttachmentSourceBlock,
    settings: AttachmentSettings,
    route_formats: frozenset[str],
    remaining: int,
) -> AttachmentBlock:
    if source.kind == "image":
        if source.mime not in route_formats:
            raise _error("attachment_route_format_not_proved", "Формат не доказан")
        limit = settings.max_image_bytes
    else:
        _check_document(source.mime, settings)
        limit = settings.max_document_bytes
    data = _decode(source, limit, remaining)
    return AttachmentBlock(
        kind=source.kind,
        mime=source.mime,
        data=data,
        byte_length=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        source_turn=source.source_turn,
        source_index=source.source_index,
    )


def validate_attachment_set(
    blocks: Sequence[AttachmentSourceBlock],
    settings: AttachmentSettings,
    route_formats: frozenset[str],
) -> AttachmentSet:
    """Возвращает набор только после успешной проверки всех блоков в исходном порядке."""
    validated: list[AttachmentBlock] = []
    images = documents = image_bytes = total = tokens = 0
    for source in blocks:
        if not isinstance(source, AttachmentSourceBlock):
            raise _invalid("Ожидался типизированный блок вложения")
        remaining = settings.max_total_attachment_bytes - total
        if source.kind == "image":
            images += 1
            remaining = min(remaining, settings.max_total_image_bytes - image_bytes)
        else:
            documents += 1
        if images > settings.max_images or documents > settings.max_documents:
            raise _too_large()
        block = _read_block(source, settings, route_formats, remaining)
        block = _inspect(block, settings)
        if source.kind == "image":
            image_bytes += block.byte_length
        total += block.byte_length
        tokens += block.token_estimate
        validated.append(block)
    return AttachmentSet(
        blocks=tuple(validated),
        total_bytes=total,
        total_tokens=tokens,
        images_present=images,
        documents_present=documents,
    )
