"""Нормализация серверно-валидированных инлайн-изображений.

Один фасад для двух проводных форматов: MSP v1 (`msp_image_parts`:
base64Data + mediaType) и Codex app-server v2 (`codex_image_parts`:
UserInput `{"type": "image", "url": "data:<mime>;base64,<b64>"}`).
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping, Sequence
from typing import cast

_MIME = re.compile(r"image/[A-Za-z0-9][A-Za-z0-9.+-]*")
_MIME_KEYS = ("mime", "mediaType", "media_type", "mime_type")


def _decode(raw: object) -> bytes:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, str):
        try:
            return base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            return b""
    return b""


def _field(item: object, key: str) -> object:
    """Читает поле из Mapping или из атрибута объекта (например ImageAttachment)."""
    if isinstance(item, Mapping):
        return cast(Mapping[str, object], item).get(key)
    return getattr(item, key, None)


def _mime(item: object) -> str:
    for key in _MIME_KEYS:
        value = _field(item, key)
        if isinstance(value, str) and _MIME.fullmatch(value):
            return value
    return ""


def _normalize_one(item: object) -> dict[str, object] | None:
    mime, data = _mime(item), _decode(_field(item, "data"))
    return {"mime": mime, "data": data} if mime and data else None


def normalize_inline_images(raw: object) -> list[dict[str, object]]:
    """Возвращает список {mime, data: bytes}; некорректные элементы отбрасываются."""
    if not isinstance(raw, (list, tuple)):
        return []
    normalized = (_normalize_one(item) for item in cast(Sequence[object], raw))
    return [image for image in normalized if image is not None]


def msp_image_parts(images: object) -> list[dict[str, str]]:
    """Транслирует изображения в MSP v1 TurnInputPart (ascii base64 + mediaType)."""
    return [
        {
            "type": "image",
            "base64Data": base64.b64encode(cast(bytes, image["data"])).decode("ascii"),
            "mediaType": cast(str, image["mime"]),
        }
        for image in normalize_inline_images(images)
    ]


def codex_image_parts(images: object) -> list[dict[str, str]]:
    """Транслирует изображения в Codex app-server v2 UserInput (data URL)."""
    return [
        {
            "type": "image",
            "url": f"data:{cast(str, image['mime'])};base64,"
            f"{base64.b64encode(cast(bytes, image['data'])).decode('ascii')}",
        }
        for image in normalize_inline_images(images)
    ]
