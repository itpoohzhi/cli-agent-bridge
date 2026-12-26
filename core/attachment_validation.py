"""Атомарная валидация вложений одного сообщения без внешнего I/O."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Literal, cast

from core.attachment_container import inspect_ooxml_container
from core.attachment_contract import (
    AttachmentBlock,
    AttachmentError,
    AttachmentSet,
    AttachmentSettings,
    make_attachment_error,
)
from core.attachment_image import validate_image_bytes
from core.attachment_pdf import inspect_pdf_bytes

__all__ = ("validate_attachment_set",)

_Kind = Literal["image", "document"]
_OPENXML = "application/vnd.openxmlformats-officedocument."
_PPTX = _OPENXML + "presentationml.presentation"
_DISABLED_OFFICE = MappingProxyType(
    {
        "docx": _OPENXML + "wordprocessingml.document",
        "xlsx": _OPENXML + "spreadsheetml.sheet",
        "odp": "application/vnd.oasis.opendocument.presentation",
    }
)
_FILE_MIMES = MappingProxyType(
    {**_DISABLED_OFFICE, "pptx": _PPTX, "pdf": "application/pdf", "txt": "text/plain"}
)
_EXTERNAL = re.compile(r"^\s*(?:(?:https?|file|ftp):)?//", re.IGNORECASE)
_DATA_URL = re.compile(r"data:([^;,\s]+);base64,", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Source:
    mime: str
    payload: str
    text: bool = False


def _invalid(message: str) -> AttachmentError:
    return make_attachment_error("attachment_invalid_structure", message)


def _too_large() -> AttachmentError:
    return make_attachment_error("attachment_payload_too_large", "Превышен лимит вложений")


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _invalid("Ожидался объект вложения")
    return cast(Mapping[str, object], value)


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise _invalid("Ожидалась строка в описании вложения")
    return value


def _reject_external(value: object) -> None:
    if isinstance(value, str) and _EXTERNAL.match(value):
        raise make_attachment_error("attachment_external_url", "Внешний URL вложения запрещён")


def _inline(payload: str, mime: str = "") -> _Source:
    _reject_external(payload)
    if match := _DATA_URL.match(payload):
        declared = match[1].lower()
        if mime and mime != declared:
            raise _invalid("Несогласованные MIME-типы вложения")
        return _Source(declared, payload[match.end() :])
    if not mime:
        raise _invalid("Отсутствует MIME-тип вложения")
    return _Source(mime, payload)


def _source_field(source: Mapping[str, object]) -> _Source:
    kind = source.get("type")
    payload = _string(source.get("data"))
    mime = _string(source.get("media_type")).lower()
    if kind == "text" and mime == "text/plain":
        return _Source(mime, payload, text=True)
    if kind != "base64":
        raise _invalid("Неизвестный способ кодирования вложения")
    return _inline(payload, mime)


def _file_source(file: Mapping[str, object]) -> _Source:
    data = _string(file.get("file_data"))
    mime = file.get("mime", file.get("mime_type", file.get("media_type")))
    if mime is None and not _DATA_URL.match(data):
        extension = _string(file.get("filename", "")).rpartition(".")[2].lower()
        mime = _FILE_MIMES.get(extension)
    return _inline(data, "" if mime is None else _string(mime).lower())


def _source(block: Mapping[str, object], kind: _Kind) -> _Source:
    for key in ("url", "file_url", "image_url", "file", "source", "file_data"):
        value = block.get(key)
        if isinstance(value, Mapping):
            for field in ("url", "file_url", "file_data"):
                _reject_external(_mapping(value).get(field))
        else:
            _reject_external(value)
    if "source" in block:
        return _source_field(_mapping(block["source"]))
    if kind == "document":
        return _file_source(_mapping(block.get("file", block)))
    url = block.get("image_url", block.get("url"))
    return _inline(_string(_mapping(url).get("url") if isinstance(url, Mapping) else url))


def _decode(source: _Source, limit: int, remaining: int) -> bytes:
    """Ограничивает аллокацию до декодирования, сверяет фактические байты после."""
    payload = source.payload
    if source.text:
        if len(payload) > min(limit, remaining):
            raise _too_large()
        try:
            data = payload.encode("utf-8")
        except UnicodeEncodeError as error:
            raise _invalid("Некорректный текст UTF-8") from error
    else:
        upper = (len(payload) * 3) // 4
        padding = int(payload.endswith("=")) + int(payload.endswith("=="))
        if upper > limit or upper - padding > remaining:
            raise _too_large()
        try:
            data = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError) as error:
            raise _invalid("Некорректная строка base64") from error
    if len(data) > min(limit, remaining):
        raise _too_large()
    return data


def _check_document(mime: str, settings: AttachmentSettings) -> None:
    if mime in _DISABLED_OFFICE.values():
        raise make_attachment_error("office_format_not_enabled", "Формат Office не включён")
    if mime not in settings.allowed_document_types:
        raise make_attachment_error("attachment_type_not_allowed", "Тип документа запрещён")
    if mime == _PPTX:
        if not settings.office_enabled:
            raise make_attachment_error("office_converter_disabled", "Конвертер Office выключен")
    elif not settings.documents_enabled or mime not in ("application/pdf", "text/plain"):
        raise make_attachment_error("attachment_type_not_allowed", "Тип документа отключён")


def _inspect(block: AttachmentBlock, settings: AttachmentSettings) -> AttachmentBlock:
    if block.kind == "image":
        img = validate_image_bytes(block.data, block.mime, settings)
        return replace(block, width=img.width, height=img.height, token_estimate=img.token_estimate)
    if block.mime == _PPTX:
        inspect_ooxml_container(block.data, block.mime, settings)
        return block
    if block.mime == "application/pdf":
        pdf = inspect_pdf_bytes(block.data, settings)
        return replace(block, page_count=pdf.page_count, token_estimate=pdf.token_estimate)
    try:
        block.data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise _invalid("Документ не является текстом UTF-8") from error
    return replace(block, token_estimate=max(1, block.byte_length // 4))


def _position(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _invalid("Некорректная позиция вложения")
    return value


def _kind(block_type: object, role: str) -> _Kind:
    if role != "user":
        raise make_attachment_error("attachment_role_not_supported", "Недопустимая роль вложения")
    if block_type in ("image_url", "image", "input_image"):
        return "image"
    if block_type in ("document", "file", "input_file"):
        return "document"
    raise make_attachment_error("attachment_unsupported_block_type", "Неизвестный тип блока")


def _read_block(
    raw: Mapping[str, object],
    kind: _Kind,
    settings: AttachmentSettings,
    route_formats: frozenset[str],
    remaining: int,
) -> tuple[str, bytes]:
    source = _source(raw, kind)
    if kind == "image":
        if not route_formats or source.mime not in route_formats:
            raise make_attachment_error("attachment_route_format_not_proved", "Формат не доказан")
        limit = settings.max_image_bytes
    else:
        _check_document(source.mime, settings)
        limit = settings.max_document_bytes
    return source.mime, _decode(source, limit, remaining)


def _block(
    raw: Mapping[str, object], index: int, kind: _Kind, mime: str, data: bytes
) -> AttachmentBlock:
    return AttachmentBlock(
        kind=kind,
        mime=mime,
        data=data,
        byte_length=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        source_turn=_position(raw.get("source_turn", 0)),
        source_index=_position(raw.get("source_index", index)),
    )


def validate_attachment_set(
    raw_blocks: Sequence[Mapping[str, object]],
    settings: AttachmentSettings,
    route_formats: frozenset[str],
    role: str = "user",
) -> AttachmentSet:
    """Возвращает набор только после успешной проверки всех блоков в исходном порядке."""
    blocks: list[AttachmentBlock] = []
    images = documents = image_bytes = total = tokens = 0
    for index, raw in enumerate(raw_blocks):
        block_type = _mapping(raw).get("type")
        if block_type == "text":
            continue
        kind = _kind(block_type, role)
        remaining = settings.max_total_attachment_bytes - total
        if kind == "image":
            images += 1
            remaining = min(remaining, settings.max_total_image_bytes - image_bytes)
        else:
            documents += 1
        if images > settings.max_images or documents > settings.max_documents:
            raise _too_large()
        mime, data = _read_block(raw, kind, settings, route_formats, remaining)
        block = _inspect(_block(raw, index, kind, mime, data), settings)
        if kind == "image":
            image_bytes += block.byte_length
        total += block.byte_length
        tokens += block.token_estimate
        blocks.append(block)
    return AttachmentSet(
        blocks=tuple(blocks),
        total_bytes=total,
        total_tokens=tokens,
        images_present=images,
        documents_present=documents,
    )
