"""Чистая структурная проверка изображений PNG, JPEG, GIF и WebP без PIL."""
from __future__ import annotations

import zlib
from collections.abc import Callable
from dataclasses import dataclass
from types import MappingProxyType

from core.attachment_contract import AttachmentError, AttachmentSettings, make_attachment_error

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SOI = b"\xff\xd8"
_JPEG_EOI = b"\xff\xd9"
_JPEG_SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2})
_JPEG_STANDALONE_MARKERS = frozenset({0x01, *range(0xD0, 0xD8)})
_JPEG_UNEXPECTED_MARKERS = frozenset({0x00, 0xD8, 0xD9, 0xDA})
_GIF_SIGNATURES = (b"GIF87a", b"GIF89a")
_GIF_HEADER_LEN = 13
_GIF_EXTENSION = 0x21
_GIF_IMAGE = 0x2C
_GIF_TRAILER = 0x3B
_VP8_START_CODE = b"\x9d\x01\x2a"
_VP8L_SIGNATURE = 0x2F


@dataclass(frozen=True, slots=True)
class ImageInfo:
    """Проверенные метаданные изображения."""

    mime: str
    width: int
    height: int
    byte_length: int
    token_estimate: int


def _invalid(message: str) -> AttachmentError:
    """Ошибка повреждённой или несогласованной структуры изображения."""
    return make_attachment_error("attachment_invalid_structure", message)


def _detect_mime(data: bytes) -> str | None:
    """Определяет формат только по сигнатуре содержимого."""
    if data.startswith(_PNG_SIGNATURE):
        return "image/png"
    if data.startswith(_JPEG_SOI):
        return "image/jpeg"
    if data.startswith(_GIF_SIGNATURES):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _png_chunk(data: bytes, offset: int) -> tuple[bytes, bytes, int]:
    """Читает чанк PNG, проверяя длину и CRC32; возвращает тип, тело и конец."""
    length = int.from_bytes(data[offset:offset + 4], "big")
    end = offset + 12 + length
    if end > len(data):
        raise _invalid("PNG: чанк выходит за конец потока")
    checked = memoryview(data)[offset + 4:end - 4]
    if zlib.crc32(checked) != int.from_bytes(data[end - 4:end], "big"):
        raise _invalid("PNG: неверная контрольная сумма чанка")
    kind = bytes(checked[:4])
    body = bytes(checked[4:]) if kind == b"IHDR" else b""
    return kind, body, end


def _png_dimensions(data: bytes) -> tuple[int, int]:
    """Обходит все чанки: первый IHDR, поток заканчивается ровно на IEND."""
    kind, header, offset = _png_chunk(data, len(_PNG_SIGNATURE))
    if kind != b"IHDR" or len(header) != 13:
        raise _invalid("PNG: первым должен идти корректный IHDR")
    while offset < len(data):
        kind, _, offset = _png_chunk(data, offset)
        if kind == b"IHDR":
            raise _invalid("PNG: повторный IHDR")
        if kind == b"IEND":
            if offset != len(data):
                raise _invalid("PNG: лишние данные после IEND")
            return int.from_bytes(header[:4], "big"), int.from_bytes(header[4:8], "big")
    raise _invalid("PNG: отсутствует IEND")


def _jpeg_marker(data: bytes, offset: int) -> tuple[int, int]:
    """Читает маркер JPEG с учётом заполняющих байтов 0xFF."""
    if offset >= len(data) or data[offset] != 0xFF:
        raise _invalid("JPEG: ожидался маркер сегмента")
    while offset < len(data) and data[offset] == 0xFF:
        offset += 1
    if offset >= len(data):
        raise _invalid("JPEG: поток оборван на маркере")
    return data[offset], offset + 1


def _jpeg_segment_end(data: bytes, offset: int) -> int:
    """Проверяет длину сегмента JPEG и возвращает позицию после него."""
    length = int.from_bytes(data[offset:offset + 2], "big")
    end = offset + length
    if length < 2 or end > len(data):
        raise _invalid("JPEG: некорректная длина сегмента")
    return end


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """Идёт по сегментам до SOF0/1/2 и требует финальный EOI."""
    if not data.endswith(_JPEG_EOI):
        raise _invalid("JPEG: отсутствует финальный EOI")
    offset = len(_JPEG_SOI)
    while True:
        marker, offset = _jpeg_marker(data, offset)
        if marker in _JPEG_STANDALONE_MARKERS:
            continue
        if marker in _JPEG_UNEXPECTED_MARKERS:
            raise _invalid("JPEG: кадр SOF0/SOF1/SOF2 не найден")
        end = _jpeg_segment_end(data, offset)
        if marker in _JPEG_SOF_MARKERS:
            if end - offset < 8 or end > len(data) - len(_JPEG_EOI):
                raise _invalid("JPEG: повреждён заголовок кадра")
            height = int.from_bytes(data[offset + 3:offset + 5], "big")
            return int.from_bytes(data[offset + 5:offset + 7], "big"), height
        offset = end


def _gif_palette_size(packed: int) -> int:
    """Размер цветовой таблицы GIF по байту флагов."""
    return 3 * (2 << (packed & 0x07)) if packed & 0x80 else 0


def _gif_skip_sub_blocks(data: bytes, offset: int) -> int:
    """Пропускает цепочку подблоков GIF вместе с нулевым терминатором."""
    while offset < len(data):
        size = data[offset]
        offset += size + 1
        if size == 0:
            return offset
    raise _invalid("GIF: поток оборван внутри блока данных")


def _gif_skip_block(data: bytes, offset: int) -> int:
    """Пропускает расширение или кадр GIF целиком."""
    introducer = data[offset]
    if introducer == _GIF_EXTENSION:
        return _gif_skip_sub_blocks(data, offset + 2)
    if introducer != _GIF_IMAGE or offset + 10 > len(data):
        raise _invalid("GIF: неизвестный или оборванный блок")
    table_end = offset + 10 + _gif_palette_size(data[offset + 9])
    return _gif_skip_sub_blocks(data, table_end + 1)


def _gif_dimensions(data: bytes) -> tuple[int, int]:
    """Проверяет дескриптор экрана, границы всех блоков и финальный trailer."""
    if len(data) <= _GIF_HEADER_LEN or data[-1] != _GIF_TRAILER:
        raise _invalid("GIF: отсутствует заголовок или trailer")
    offset = _GIF_HEADER_LEN + _gif_palette_size(data[10])
    while offset < len(data) and data[offset] != _GIF_TRAILER:
        offset = _gif_skip_block(data, offset)
    if offset != len(data) - 1:
        raise _invalid("GIF: поток оборван или содержит данные после trailer")
    return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")


def _webp_chunks(data: bytes) -> list[tuple[bytes, int, int]]:
    """Возвращает тип, начало и длину каждого чанка, проверяя границы RIFF."""
    chunks: list[tuple[bytes, int, int]] = []
    offset = 12
    while offset < len(data):
        start = offset + 8
        size = int.from_bytes(data[offset + 4:start], "little")
        if start + size > len(data):
            raise _invalid("WebP: чанк выходит за конец потока")
        chunks.append((data[offset:offset + 4], start, size))
        offset = start + size + (size & 1)
    if not chunks:
        raise _invalid("WebP: отсутствуют чанки")
    return chunks


def _webp_frame_dimensions(kind: bytes, body: bytes) -> tuple[int, int]:
    """Извлекает размеры из заголовка VP8X, VP8L или ключевого кадра VP8."""
    if kind == b"VP8X" and len(body) >= 10:
        width = int.from_bytes(body[4:7], "little") + 1
        return width, int.from_bytes(body[7:10], "little") + 1
    if kind == b"VP8L" and len(body) >= 5 and body[0] == _VP8L_SIGNATURE:
        bits = int.from_bytes(body[1:5], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    is_keyframe = len(body) >= 10 and not body[0] & 1
    if kind == b"VP8 " and is_keyframe and body[3:6] == _VP8_START_CODE:
        width = int.from_bytes(body[6:8], "little") & 0x3FFF
        return width, int.from_bytes(body[8:10], "little") & 0x3FFF
    raise _invalid("WebP: не распознан заголовок кадра")


def _webp_dimensions(data: bytes) -> tuple[int, int]:
    """Сверяет размер RIFF и читает размеры из первого чанка."""
    if int.from_bytes(data[4:8], "little") + 8 != len(data):
        raise _invalid("WebP: размер RIFF не совпадает с длиной потока")
    kind, start, size = _webp_chunks(data)[0]
    return _webp_frame_dimensions(kind, data[start:start + min(size, 10)])


_PARSERS: MappingProxyType[str, Callable[[bytes], tuple[int, int]]] = MappingProxyType({
    "image/png": _png_dimensions,
    "image/jpeg": _jpeg_dimensions,
    "image/gif": _gif_dimensions,
    "image/webp": _webp_dimensions,
})


def estimate_image_tokens(width: int, height: int, settings: AttachmentSettings) -> int:
    """Оценивает токены изображения по площади в границах из настроек."""
    raw = (width * height) // max(settings.image_tokens_divisor, 1)
    return min(max(raw, settings.image_tokens_min), settings.image_tokens_max)


def validate_image_bytes(
    data: bytes, declared_mime: str, settings: AttachmentSettings,
) -> ImageInfo:
    """Проверяет размер, формат, структуру и число пикселей изображения."""
    if not data or len(data) > settings.max_image_bytes:
        raise make_attachment_error(
            "attachment_payload_too_large", "Изображение пустое или превышает лимит байт",
        )
    declared = declared_mime.lower()
    detected = _detect_mime(data)
    if detected is None or detected != declared:
        raise _invalid("Содержимое не соответствует заявленному типу изображения")
    if declared not in settings.allowed_image_types:
        raise make_attachment_error(
            "attachment_type_not_allowed", "Тип изображения не разрешён",
        )
    width, height = _PARSERS[detected](data)
    if width <= 0 or height <= 0:
        raise _invalid("Нулевые размеры изображения")
    if width * height > settings.max_image_pixels:
        raise make_attachment_error(
            "attachment_payload_too_large", "Превышен лимит пикселей изображения",
        )
    tokens = estimate_image_tokens(width, height, settings)
    return ImageInfo(detected, width, height, len(data), tokens)
