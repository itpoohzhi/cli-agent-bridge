"""Чистая валидация и нормализация image_url-блоков для GoPro OpenAI API (zero I/O)."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import cast

from core.gopro_codec_history import GoProRequestError
from core.gopro_limits import GoProLimits

__all__ = ["ImageBudget", "normalize_image_url_block", "strip_image_urls_for_budget"]

_BAD_REQUEST: int = int(HTTPStatus.BAD_REQUEST)
_ALLOWED_ROLES: frozenset[str] = frozenset({"user", "tool"})
_BLOCK_KEYS: frozenset[str] = frozenset({"type", "image_url"})
_IMAGE_URL_KEYS: frozenset[str] = frozenset({"url", "detail"})
_ALLOWED_DETAILS: frozenset[str] = frozenset({"auto", "low", "high"})
_DATA_PREFIX: str = "data:"
_BASE64_MARKER: str = ";base64,"
_MAGIC_SIGNATURES: Mapping[str, bytes] = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
}


@dataclass(slots=True)
class ImageBudget:
    """Счётчик количества и суммарного объёма декодированных изображений запроса."""

    count: int = 0
    total_bytes: int = 0


def _reject(message: str) -> GoProRequestError:
    """Возвращает fail-closed HTTP 400 без фрагментов клиентских данных."""
    return GoProRequestError(_BAD_REQUEST, message)


def _mapping(value: object, context: str) -> Mapping[str, object]:
    """Требует JSON-объект со строковыми ключами."""
    if not isinstance(value, dict):
        raise _reject(f"{context}: нужен JSON-объект")
    raw = cast("dict[object, object]", value)
    if any(not isinstance(key, str) for key in raw):
        raise _reject(f"{context}: нужны строковые ключи")
    return cast("Mapping[str, object]", raw)


def _parse_data_uri(raw_url: object, allowed_mimes: tuple[str, ...]) -> tuple[str, str]:
    """Разбирает data:<mime>;base64,<payload> и отвергает любые внешние URL."""
    if not isinstance(raw_url, str) or not raw_url.startswith(_DATA_PREFIX):
        raise _reject("messages.content.image_url.url: требуется data:<mime>;base64,<payload>")
    rest = raw_url.removeprefix(_DATA_PREFIX)
    marker_pos = rest.find(_BASE64_MARKER)
    if marker_pos <= int():
        raise _reject("messages.content.image_url.url: требуется data:<mime>;base64,<payload>")
    mime = rest[:marker_pos].lower()
    if mime not in allowed_mimes:
        raise _reject("messages.content.image_url.url: неподдерживаемый MIME-тип")
    payload = rest[marker_pos + len(_BASE64_MARKER) :]
    if not payload:
        raise _reject("messages.content.image_url.url: пустой base64")
    return mime, payload


def _extract_detail(image_obj: Mapping[str, object]) -> str | None:
    """Проверяет необязательное поле detail по allowlist."""
    if "detail" not in image_obj:
        return None
    detail = image_obj["detail"]
    if not isinstance(detail, str) or detail not in _ALLOWED_DETAILS:
        raise _reject("messages.content.image_url.detail: неверное значение")
    return detail


def _decode_and_verify(
    mime: str, payload: str, limits: GoProLimits, budget: ImageBudget,
) -> None:
    """Декодирует base64, проверяет лимиты из SSOT и magic bytes."""
    next_count = budget.count + 1
    if next_count > limits.max_images_per_request:
        raise _reject("messages.content.image_url: превышено число изображений")
    try:
        decoded = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise _reject("messages.content.image_url.url: некорректный base64") from None
    if not decoded:
        raise _reject("messages.content.image_url.url: пустое изображение")
    size = len(decoded)
    if size > limits.max_image_bytes:
        raise _reject("messages.content.image_url: превышен размер изображения")
    next_total = budget.total_bytes + size
    if next_total > limits.max_total_image_bytes:
        raise _reject("messages.content.image_url: превышен суммарный размер изображений")
    signature = _MAGIC_SIGNATURES.get(mime)
    if signature is None or not decoded.startswith(signature):
        raise _reject("messages.content.image_url: сигнатура не соответствует MIME")
    budget.count = next_count
    budget.total_bytes = next_total


def normalize_image_url_block(
    block: Mapping[str, object], role: str, limits: GoProLimits, budget: ImageBudget,
) -> dict[str, object]:
    """Валидирует и нормализует content-блок image_url по строгому allowlist."""
    if role not in _ALLOWED_ROLES:
        raise _reject("messages.content.image_url: изображения разрешены только для user/tool")
    if set(block) - _BLOCK_KEYS:
        raise _reject("messages.content.image_url: недопустимые ключи блока")
    image_obj = _mapping(block.get("image_url"), "messages.content.image_url")
    if set(image_obj) - _IMAGE_URL_KEYS:
        raise _reject("messages.content.image_url: недопустимые ключи")
    mime, payload = _parse_data_uri(image_obj.get("url"), limits.allowed_image_mimes)
    detail = _extract_detail(image_obj)
    _decode_and_verify(mime, payload, limits, budget)
    normalized: dict[str, object] = {"url": f"{_DATA_PREFIX}{mime}{_BASE64_MARKER}{payload}"}
    if detail is not None:
        normalized["detail"] = detail
    return {"type": "image_url", "image_url": normalized}


def _strip_block(block: object) -> tuple[object, bool]:
    """Возвращает копию image_url-блока с пустым url без мутации исходного объекта."""
    if not isinstance(block, Mapping):
        return block, False
    mapping = cast("Mapping[str, object]", block)
    if mapping.get("type") != "image_url":
        return mapping, False
    raw_image = mapping.get("image_url")
    if not isinstance(raw_image, Mapping):
        return mapping, False
    stripped_image = dict(cast("Mapping[str, object]", raw_image))
    stripped_image["url"] = ""
    stripped_block = dict(mapping)
    stripped_block["image_url"] = stripped_image
    return stripped_block, True


def strip_image_urls_for_budget(
    messages: list[dict[str, object]],
) -> tuple[list[dict[str, object]], int]:
    """Готовит копию messages для оценки бюджета символов, обнуляя image_url.url."""
    stripped_messages: list[dict[str, object]] = []
    image_count = 0
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            stripped_messages.append(message)
            continue
        stripped_content: list[object] = []
        replaced = False
        for item in cast("list[object]", content):
            new_item, is_image = _strip_block(item)
            stripped_content.append(new_item)
            if is_image:
                image_count += 1
                replaced = True
        if replaced:
            copied = dict(message)
            copied["content"] = stripped_content
            stripped_messages.append(copied)
        else:
            stripped_messages.append(message)
    return stripped_messages, image_count
