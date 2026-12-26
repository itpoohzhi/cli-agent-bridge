"""Чистая инспекция ZIP/OOXML в памяти, без распаковки на диск."""
from __future__ import annotations

import copy
import io
import posixpath
import struct
import zipfile
import zlib
from dataclasses import dataclass
from xml.etree import ElementTree

from core.attachment_contract import AttachmentError, AttachmentSettings, make_attachment_error

_PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_CONTENT_TYPES = "[content_types].xml"
_PRESENTATION = "ppt/presentation.xml"
_SLIDES_DIR = "ppt/slides"
_SYMLINK_MODE = 0o120000
_FILE_TYPE_MASK = 0o170000
_ENCRYPTED_FLAG = 0x1
# Только STORED и DEFLATED: для bzip2/lzma zipfile не ограничивает выход распаковки.
_ALLOWED_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_MACRO_SUFFIXES = ("vbaproject.bin", ".xlsm", ".pptm", ".docm")
_MACRO_PATHS = ("/embeddings/oleobject", "activex/")
_MACRO_CONTENT_TYPES = ("macroenabled", "vbaproject")
_HYPERLINK_SUFFIX = "/relationships/hyperlink"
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


def _read_entry(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    """Читает запись с потолком по реальным байтам, не доверяя заголовку."""
    probe = copy.copy(info)
    # zipfile обрезает поток по file_size, поэтому для проверки поднимаем его до потолка.
    probe.file_size = limit + 1
    with archive.open(probe) as stream:
        payload = stream.read(limit + 1)
    if len(payload) > info.file_size:
        raise _zip_bomb("Реальный размер записи больше заявленного")
    if len(payload) != info.file_size:
        raise _invalid("Реальный размер записи меньше заявленного")
    return payload


def _parse_xml(payload: bytes) -> ElementTree.Element:
    """Разбирает XML, заранее отвергая DTD, сущности и не-ASCII-совместимые кодировки."""
    # NUL означает UTF-16/32, где байтовый поиск DOCTYPE/ENTITY не сработал бы.
    if b"\x00" in payload or b"<!DOCTYPE" in payload or b"<!ENTITY" in payload:
        raise _invalid("XML с DTD, сущностями или неподдерживаемой кодировкой")
    try:
        return ElementTree.fromstring(payload)
    except (ElementTree.ParseError, LookupError, ValueError) as error:
        raise _invalid("Некорректный XML в контейнере") from error


def _reject_macro_types(root: ElementTree.Element) -> None:
    """Отвергает объявления макросных типов в [Content_Types].xml."""
    for element in root.iter():
        for value in element.attrib.values():
            lowered = value.lower()
            if any(mark in lowered for mark in _MACRO_CONTENT_TYPES):
                raise make_attachment_error(
                    "attachment_macro_forbidden", "Макросный тип содержимого запрещён",
                )


def _scan_relationships(root: ElementTree.Element) -> bool:
    """Разрешает внешними только гиперссылки; сообщает об их наличии."""
    has_hyperlinks = False
    for element in root.iter():
        if element.get("TargetMode", "").strip().lower() != "external":
            continue
        if not element.get("Type", "").endswith(_HYPERLINK_SUFFIX):
            raise make_attachment_error(
                "attachment_external_link", "Автозагружаемая внешняя связь запрещена",
            )
        has_hyperlinks = True
    return has_hyperlinks


def _inspect_parts(
    archive: zipfile.ZipFile, index: dict[str, zipfile.ZipInfo], limit: int,
) -> bool:
    """Проверяет типы содержимого и все relationships."""
    content_types = _read_entry(archive, index[_CONTENT_TYPES], limit)
    _reject_macro_types(_parse_xml(content_types))
    has_hyperlinks = False
    for key, info in index.items():
        if key.endswith(".rels"):
            root = _parse_xml(_read_entry(archive, info, limit))
            has_hyperlinks = _scan_relationships(root) or has_hyperlinks
    return has_hyperlinks


def _is_slide(key: str) -> bool:
    """Соответствует ли запись шаблону ppt/slides/slide*.xml."""
    folder, name = posixpath.split(key)
    return folder == _SLIDES_DIR and name.startswith("slide") and name.endswith(".xml")


def _inspect_archive(
    archive: zipfile.ZipFile, packed_size: int, mime: str, settings: AttachmentSettings,
) -> ContainerInfo:
    """Проверяет бюджеты, обязательные части и содержимое открытого архива."""
    infos = archive.infolist()
    index = _index_entries(infos, settings.max_zip_entries)
    limit = int(min(
        settings.max_zip_uncompressed_bytes, max(packed_size, 1) * settings.max_zip_ratio,
    ))
    total = sum(info.file_size for info in infos)
    if total > limit:
        raise _zip_bomb("Превышен объём или коэффициент распаковки")
    missing_presentation = mime == _PPTX_MIME and _PRESENTATION not in index
    if _CONTENT_TYPES not in index or missing_presentation:
        raise _invalid("Отсутствуют обязательные части OOXML")
    has_hyperlinks = _inspect_parts(archive, index, limit)
    slides = sum(1 for key in index if _is_slide(key))
    return ContainerInfo(mime, len(infos), total, slides, has_hyperlinks)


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
            return _inspect_archive(archive, len(data), mime.lower(), settings)
    except AttachmentError:
        raise
    except _ZIP_FAILURES as error:
        raise _invalid("Повреждённый ZIP-контейнер") from error
