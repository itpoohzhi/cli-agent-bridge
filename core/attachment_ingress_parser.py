"""Разбор входных блоков вложений без декодирования их содержимого."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from core.attachment_contract import (
    PDF_MIME,
    PPTX_MIME,
    TEXT_MIME,
    AttachmentError,
    AttachmentSettings,
    make_attachment_error,
)

__all__ = ("AttachmentSourceBlock", "parse_attachment_source_blocks")

_Kind = Literal["image", "document"]
_OPENXML = "application/vnd.openxmlformats-officedocument."
_DISABLED_OFFICE = MappingProxyType(
    {
        "docx": _OPENXML + "wordprocessingml.document",
        "xlsx": _OPENXML + "spreadsheetml.sheet",
        "odp": "application/vnd.oasis.opendocument.presentation",
    }
)
DISABLED_OFFICE_MIMES = frozenset(_DISABLED_OFFICE.values())
_FILE_MIMES = MappingProxyType(
    {**_DISABLED_OFFICE, "pptx": PPTX_MIME, "pdf": PDF_MIME, "txt": TEXT_MIME}
)
_EXTERNAL = re.compile(r"^\s*(?:(?:https?|file|ftp):)?//", re.IGNORECASE)
_DATA_URL = re.compile(r"data:([^;,\s]+);base64,", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class AttachmentSourceBlock:
    """Источник вложения с позицией в исходном сообщении."""

    kind: Literal["image", "document"]
    mime: str
    payload: str
    is_text: bool
    source_turn: int
    source_index: int


@dataclass(frozen=True, slots=True)
class _Source:
    mime: str
    payload: str
    text: bool = False


def _invalid(message: str) -> AttachmentError:
    return make_attachment_error("attachment_invalid_structure", message)


def _too_large() -> AttachmentError:
    return make_attachment_error(
        "attachment_payload_too_large", "Превышен лимит вложений"
    )


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise _invalid("Ожидался объект вложения")
    return value


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise _invalid("Ожидалась строка в описании вложения")
    return value


def _reject_external(value: object) -> None:
    if isinstance(value, str) and _EXTERNAL.match(value):
        raise make_attachment_error(
            "attachment_external_url", "Внешний URL вложения запрещён"
        )


def _inline(payload: str, mime: str = "", *, limit: int) -> tuple[_Source, int]:
    _reject_external(payload)
    start = 0
    if match := _DATA_URL.match(payload):
        declared = match[1].lower()
        if mime and mime != declared:
            raise _invalid("Несогласованные MIME-типы вложения")
        mime = declared
        start = match.end()
    elif not mime:
        raise _invalid("Отсутствует MIME-тип вложения")
    body_len = len(payload) - start
    padding = int(payload.endswith("=")) + int(payload.endswith("=="))
    size = (body_len * 3) // 4 - padding
    if body_len > 0 and size > limit:
        raise _too_large()
    return _Source(mime, payload[start:] if start else payload), max(0, size)


def _source_field(
    source: Mapping[str, object], limit: int, max_document_bytes: int
) -> tuple[_Source, int]:
    kind = source.get("type")
    payload = _string(source.get("data"))
    mime = _string(source.get("media_type")).lower()
    if kind == "text" and mime == TEXT_MIME:
        if len(payload) > min(limit, max_document_bytes):
            raise _too_large()
        return _Source(mime, payload, text=True), len(payload)
    if kind != "base64":
        raise _invalid("Неизвестный способ кодирования вложения")
    return _inline(payload, mime, limit=limit)


def _file_source(file: Mapping[str, object], limit: int) -> tuple[_Source, int]:
    data = _string(file.get("file_data"))
    mime = file.get("mime", file.get("mime_type", file.get("media_type")))
    if mime is None and not _DATA_URL.match(data):
        extension = _string(file.get("filename", "")).rpartition(".")[2].lower()
        mime = _FILE_MIMES.get(extension)
    return _inline(data, "" if mime is None else _string(mime).lower(), limit=limit)


def _source(
    block: Mapping[str, object], kind: _Kind, limits: AttachmentSettings, remaining: int
) -> tuple[_Source, int]:
    """Возвращает источник и нижнюю границу его размера в байтах."""
    for key in ("url", "file_url", "image_url", "file", "source", "file_data"):
        value = block.get(key)
        if isinstance(value, Mapping):
            nested = _mapping(value)
            for field in ("url", "file_url", "file_data"):
                _reject_external(nested.get(field))
        else:
            _reject_external(value)
    per_block = limits.max_image_bytes if kind == "image" else limits.max_document_bytes
    limit = min(per_block, remaining)
    if "source" in block:
        return _source_field(
            _mapping(block["source"]), limit, limits.max_document_bytes
        )
    if kind == "document":
        return _file_source(_mapping(block.get("file", block)), limit)
    url = block.get("image_url", block.get("url"))
    return _inline(
        _string(_mapping(url).get("url") if isinstance(url, Mapping) else url),
        limit=limit,
    )


def _position(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _invalid("Некорректная позиция вложения")
    return value


def _kind(block_type: object, role: str) -> _Kind:
    if role != "user":
        raise make_attachment_error(
            "attachment_role_not_supported", "Недопустимая роль вложения"
        )
    if block_type in ("image_url", "image", "input_image"):
        return "image"
    if block_type in ("document", "file", "input_file"):
        return "document"
    raise make_attachment_error(
        "attachment_unsupported_block_type", "Неизвестный тип блока"
    )


def parse_attachment_source_blocks(
    raw_blocks: Sequence[Mapping[str, object]],
    role: str = "user",
    *,
    settings: AttachmentSettings | None = None,
) -> tuple[AttachmentSourceBlock, ...]:
    """Пропускает текст, сохраняя исходные индексы и порядок вложений."""
    limits = settings or AttachmentSettings()
    slots = {"image": limits.max_images, "document": limits.max_documents}
    remaining = limits.max_total_attachment_bytes
    image_remaining = limits.max_total_image_bytes
    blocks: list[AttachmentSourceBlock] = []
    for index, raw in enumerate(raw_blocks):
        block = _mapping(raw)
        block_type = block.get("type")
        if block_type == "text":
            continue
        kind = _kind(block_type, role)
        if slots[kind] <= 0:
            raise _too_large()
        slots[kind] -= 1
        budget = min(remaining, image_remaining) if kind == "image" else remaining
        source, size = _source(block, kind, limits, budget)
        remaining -= size
        if kind == "image":
            image_remaining -= size
        blocks.append(
            AttachmentSourceBlock(
                kind=kind,
                mime=source.mime,
                payload=source.payload,
                is_text=source.text,
                source_turn=_position(block.get("source_turn", 0)),
                source_index=_position(block.get("source_index", index)),
            )
        )
    return tuple(blocks)
