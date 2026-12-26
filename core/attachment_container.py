"""Чистая инспекция ZIP/OOXML в памяти, без распаковки на диск."""
from __future__ import annotations

import copy
import io
import posixpath
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass
from functools import partial
from xml.parsers import expat

from core.attachment_container_rels import (
    ContentTypeMap,
    check_link_usage,
    relationship_source,
    scan_relationship,
)
from core.attachment_contract import (
    PPTX_MIME,
    AttachmentError,
    AttachmentSettings,
    make_attachment_error,
)

_LOCAL_HEADER = struct.Struct("<4sHHHHHIIIHH")
_DATA_DESCRIPTOR_FLAG = 0x8
_UTF8_FLAG = 0x800
_XML_FORBIDDEN = re.compile(rb"\x00|<!DOCTYPE|<!ENTITY", re.IGNORECASE)
_XML_OVERLAP = len(b"<!DOCTYPE") - 1
_CONTENT_TYPES = "[content_types].xml"
_INVALID_LINK_SOURCE = "Исходная часть внешней связи не имеет XML-типа"
_PRESENTATION = "ppt/presentation.xml"
_SLIDES_DIR = "ppt/slides"
_SYMLINK_MODE = 0o120000
_FILE_TYPE_MASK = 0o170000
_ENCRYPTED_FLAG = 0x1
# Только STORED и DEFLATED: для bzip2/lzma zipfile не ограничивает выход распаковки.
_ALLOWED_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_MACRO_SUFFIXES = (
    "vbaproject.bin",
    "vbadata.xml",
    ".xlsm",
    ".pptm",
    ".docm",
    ".ppam",
    ".potm",
    ".ppsm",
    ".xlam",
    ".xlsb",
    ".dotm",
)
_MACRO_PATHS = ("/embeddings/", "activex/")
_ZIP_FAILURES = (
    zipfile.BadZipFile, zlib.error, struct.error, ValueError, OverflowError,
    NotImplementedError, RuntimeError, EOFError, OSError,
)


@dataclass(frozen=True, slots=True)
class ContainerInfo:
    """Итог безопасной инспекции OOXML-контейнера."""

    mime: str
    entry_count: int
    uncompressed_bytes: int
    slide_count: int
    has_user_hyperlinks: bool


def _invalid(message: str) -> AttachmentError:
    """Ошибка повреждённой или недопустимой структуры контейнера."""
    return make_attachment_error("attachment_invalid_structure", message)


def _zip_bomb(message: str) -> AttachmentError:
    """Ошибка превышения бюджетов распаковки."""
    return make_attachment_error("attachment_zip_bomb", message)


def _entry_key(info: zipfile.ZipInfo) -> str:
    """Отвергает ZIP-slip и возвращает нормализованное имя без учёта регистра."""
    # orig_filename: в filename zipfile уже обрезал имя по NUL.
    raw = info.orig_filename
    unified = raw.replace("\\", "/")
    parts = unified.split("/")
    is_symlink = (info.external_attr >> 16) & _FILE_TYPE_MASK == _SYMLINK_MODE
    unsafe = not raw or "\x00" in raw or unified.startswith("/")
    if unsafe or ":" in parts[0] or ".." in parts or is_symlink:
        raise make_attachment_error("attachment_zip_slip", "Небезопасная запись архива", raw)
    return posixpath.normpath(unified).casefold()


def _check_entry_kind(info: zipfile.ZipInfo, key: str) -> None:
    """Запрещает макросы, OLE/ActiveX, шифрование и лишние методы сжатия."""
    if key.endswith(_MACRO_SUFFIXES) or any(mark in f"/{key}" for mark in _MACRO_PATHS):
        raise make_attachment_error(
            "attachment_macro_forbidden", "Макросы и встроенные объекты запрещены", key,
        )
    if info.flag_bits & _ENCRYPTED_FLAG or info.compress_type not in _ALLOWED_COMPRESSION:
        raise _invalid("Шифрование или метод сжатия не поддерживаются")


def _index_entries(
    infos: list[zipfile.ZipInfo], max_entries: int,
) -> dict[str, zipfile.ZipInfo]:
    """Строит индекс записей, проверяя их число, пути и дубликаты."""
    if len(infos) > max_entries:
        raise _zip_bomb("Превышено число записей архива")
    index: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        key = _entry_key(info)
        if key in index:
            raise make_attachment_error("attachment_zip_slip", "Дубликат имени в архиве", key)
        _check_entry_kind(info, key)
        index[key] = info
    return index


def _checked_end(data: bytes, offset: int, length: int) -> int:
    """Проверяет границы поля локального заголовка до чтения."""
    end = offset + length
    if offset < 0 or end > len(data):
        raise _invalid("Локальный заголовок выходит за границы ZIP")
    return end


def _check_local_header(data: bytes, info: zipfile.ZipInfo) -> None:
    """Сверяет локальный заголовок с каталогом до открытия потока."""
    start = _checked_end(data, info.header_offset, _LOCAL_HEADER.size)
    header = _LOCAL_HEADER.unpack_from(data, info.header_offset)
    signature, _, flags, method, _, _, crc, _, _, name_length, extra_length = header
    name_end = _checked_end(data, start, name_length)
    _checked_end(data, name_end, extra_length)
    filename = data[start:name_end]
    encoding = "utf-8" if info.flag_bits & _UTF8_FLAG else "cp437"
    if (
        signature != b"PK\x03\x04"
        or filename != info.orig_filename.encode(encoding)
        or method != info.compress_type
        or (flags ^ info.flag_bits) & (_ENCRYPTED_FLAG | _DATA_DESCRIPTOR_FLAG)
        or (not flags & _DATA_DESCRIPTOR_FLAG and crc != info.CRC)
    ):
        raise _invalid("Локальный заголовок не соответствует каталогу ZIP")


def _xml_parser(
    key: str, links: dict[str, set[str]], types: ContentTypeMap,
) -> expat.XMLParserType | None:
    """Потоковые обработчики метаданных и ссылок не строят дерево XML."""
    # Суффикс требует проверки DTD, но сам по себе не разрешает разбор источника.
    if key in links and not types.has_xml_declaration(key):
        raise _invalid(_INVALID_LINK_SOURCE)
    parser = expat.ParserCreate(namespace_separator="}")
    if key == _CONTENT_TYPES:
        parser.StartElementHandler = types.scan
    elif key.endswith(".rels"):
        parser.StartElementHandler = partial(
            scan_relationship, relationship_source(key), links
        )
    elif key in links:
        parser.StartElementHandler = partial(check_link_usage, links[key])
    else:
        return None
    return parser


def _feed_xml(parser: expat.XMLParserType | None, tail: bytes, chunk: bytes) -> bytes:
    """Проверяет все XML-части до разбора, включая маркеры на стыках чанков."""
    window = tail + chunk
    if _XML_FORBIDDEN.search(window):
        raise _invalid("XML с DTD, сущностями или неподдерживаемой кодировкой")
    if parser is not None:
        try:
            parser.Parse(chunk, not chunk)
        except AttachmentError:
            raise
        except (expat.ExpatError, LookupError, ValueError) as error:
            raise _invalid("Некорректный XML в контейнере") from error
    return window[-_XML_OVERLAP:]


def _read_entry(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    remaining: int,
    xml: bool,
    parser: expat.XMLParserType | None,
) -> int:
    """Проверяет реальный размер и CRC записи, удерживая только текущий чанк."""
    ceiling = min(remaining, info.file_size)
    probe = copy.copy(info)
    probe.file_size = ceiling + 1
    # На лишнем байте zipfile сочтёт усечённый поток завершённым. Проверяем
    # CRC сами после проверки размера, чтобы отличить переполнение от порчи.
    del probe.CRC
    tail = b""
    actual = crc = 0
    with archive.open(probe) as stream:
        while chunk := stream.read(min(io.DEFAULT_BUFFER_SIZE, ceiling + 1 - actual)):
            actual += len(chunk)
            if actual > ceiling:
                raise _zip_bomb("Реальный размер записи превышает заявленный или лимит")
            crc = zlib.crc32(chunk, crc)
            if xml:
                tail = _feed_xml(parser, tail, chunk)
    if actual != info.file_size or crc != info.CRC:
        raise _invalid("Неверный размер или CRC записи ZIP")
    if parser is not None:
        _feed_xml(parser, tail, b"")
    return actual


def _is_slide(key: str) -> bool:
    """Соответствует ли запись шаблону ppt/slides/slide*.xml."""
    folder, name = posixpath.split(key)
    return folder == _SLIDES_DIR and name.startswith("slide") and name.endswith(".xml")


def _entry_phase(key: str) -> int:
    """Типы частей, затем связи, затем их исходные части."""
    if key == _CONTENT_TYPES:
        return 0
    return 1 if key.endswith(".rels") else 2


def _check_link_sources(
    index: dict[str, zipfile.ZipInfo], links: dict[str, set[str]], types: ContentTypeMap,
) -> None:
    """Каждый источник должен попасть в XML-разбор с check_link_usage."""
    for source in links:
        if source not in index or not types.is_xml(source):
            raise _invalid(_INVALID_LINK_SOURCE)
        if source == _CONTENT_TYPES or source.endswith(".rels"):
            raise _invalid("Не удалось определить исходную часть внешней связи OOXML")


def _inspect_archive(
    archive: zipfile.ZipFile,
    data: bytes,
    mime: str,
    settings: AttachmentSettings,
) -> ContainerInfo:
    """Проверяет бюджеты, обязательные части и содержимое открытого архива."""
    infos = archive.infolist()
    index = _index_entries(infos, settings.max_zip_entries)
    limit = int(
        min(
            settings.max_zip_uncompressed_bytes,
            max(len(data), 1) * settings.max_zip_ratio,
        )
    )
    if limit < 0:
        raise _zip_bomb("Недопустимый бюджет распаковки")
    if _CONTENT_TYPES not in index or (
        mime == PPTX_MIME and _PRESENTATION not in index
    ):
        raise _invalid("Отсутствуют обязательные части OOXML")
    total = 0
    types = ContentTypeMap()
    links: dict[str, set[str]] = {}
    for key in sorted(index, key=_entry_phase):
        info = index[key]
        _check_local_header(data, info)
        xml = types.is_xml(key)
        parser = _xml_parser(key, links, types) if xml else None
        total += _read_entry(archive, info, limit - total, xml, parser)
    _check_link_sources(index, links, types)
    slides = sum(1 for key in index if _is_slide(key))
    return ContainerInfo(mime, len(infos), total, slides, bool(links))


def inspect_ooxml_container(
    data: bytes, mime: str, settings: AttachmentSettings,
) -> ContainerInfo:
    """Инспектирует OOXML-документ из памяти и возвращает его метаданные."""
    if len(data) > settings.max_document_bytes:
        raise make_attachment_error(
            "attachment_payload_too_large", "Документ превышает лимит байт",
        )
    try:
        # is_zipfile тоже внутри try: на битом каталоге он сам бросает ValueError.
        if not zipfile.is_zipfile(io.BytesIO(data)):
            raise _invalid("Документ не является ZIP-контейнером")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return _inspect_archive(archive, data, mime.lower(), settings)
    except AttachmentError:
        raise
    except _ZIP_FAILURES as error:
        raise _invalid("Повреждённый ZIP-контейнер") from error
