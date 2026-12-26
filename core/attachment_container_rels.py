"""Проверка целей связей OOXML и использования внешних гиперссылок."""

from __future__ import annotations

import posixpath
import re
from urllib.parse import unquote

from core.attachment_contract import AttachmentError, make_attachment_error

_HYPERLINK_SUFFIX = "/relationships/hyperlink"
_MACRO_REL_TYPES = ("oleobject", "package", "control", "vbaproject")
_MACRO_CONTENT_TYPES = (
    "macroenabled",
    "vbaproject",
    "oleobject",
    "activex",
    "vbadata",
    "olepackage",
)
_UNSAFE_TARGET = re.compile(r"[\\\x00-\x1f\x7f-\x9f]")
_HYPERLINK_TARGET = re.compile(
    r"(?:https?://[^/?#]+|mailto:.+)", re.IGNORECASE | re.ASCII
)


def _invalid(message: str) -> AttachmentError:
    return make_attachment_error("attachment_invalid_structure", message)


def _is_xml_content_type(content_type: str) -> bool:
    mime = content_type.split(";", 1)[0].strip().lower()
    return mime.endswith(("+xml", "+vml")) or mime in (
        "application/xml", "text/xml", "application/vnd.openxmlformats-officedocument.vmldrawing",
        "application/vnd.ms-vml",
    )


def _override_key(part_name: str) -> str:
    """Декодирует URI до проверки пути, чтобы normpath не скрыл выход за корень."""
    try:
        path = unquote(part_name, errors="strict").replace("\\", "/")
    except UnicodeDecodeError as error:
        raise _invalid("Некорректная кодировка PartName") from error
    if re.search(r"%(?![0-9a-fA-F]{2})|[?#]", part_name) or _UNSAFE_TARGET.search(path):
        raise _invalid("Недопустимый URI PartName")
    if path.startswith("//") or path.endswith("/") or ".." in path.split("/"):
        raise _invalid("Небезопасный путь PartName")
    key = posixpath.normpath(path.lstrip("/")).casefold()
    if key == "." or ":" in key.split("/", 1)[0]:
        raise _invalid("Недопустимое имя части PartName")
    return key


class ContentTypeMap:
    """Типы частей OOXML из потокового разбора [Content_Types].xml."""

    def __init__(self) -> None:
        self._defaults: dict[str, str] = {}
        self._overrides: dict[str, str] = {}

    def scan(self, tag: str, attrs: dict[str, str]) -> None:
        """Проверяет все атрибуты на макросы до регистрации типа."""
        for value in attrs.values():
            lowered = value.lower()
            if any(mark in lowered for mark in _MACRO_CONTENT_TYPES):
                raise make_attachment_error(
                    "attachment_macro_forbidden",
                    "Макросный тип содержимого запрещён",
                )
        kind = tag.rpartition("}")[2]
        if kind == "Default" and "Extension" in attrs:
            mapping, key = self._defaults, attrs["Extension"].casefold()
        elif kind == "Override":
            mapping, key = self._overrides, _override_key(attrs.get("PartName", ""))
        else:
            return
        if key in mapping:
            raise _invalid("Повторная или конфликтующая декларация ContentType")
        mapping[key] = attrs.get("ContentType", "")

    def is_xml(self, key: str) -> bool:
        """Проверка по суффиксу защищает XML от DTD даже без декларации типа."""
        key = key.casefold()
        return key.endswith((".xml", ".rels", ".vml")) or self.has_xml_declaration(key)

    def has_xml_declaration(self, key: str) -> bool:
        """Явный тип части приоритетнее типа по расширению."""
        key = key.casefold()
        extension = posixpath.splitext(key)[1].removeprefix(".")
        content_type = self._overrides.get(key, self._defaults.get(extension, ""))
        return _is_xml_content_type(content_type)


def _external_link() -> AttachmentError:
    return make_attachment_error("attachment_external_link", "Небезопасная связь OOXML")


def relationship_source(key: str) -> str:
    """ppt/slides/_rels/slide1.xml.rels → ppt/slides/slide1.xml, _rels/.rels → корень."""
    folder, name = posixpath.split(key)
    parent, marker = posixpath.split(folder)
    if marker != "_rels":
        raise make_attachment_error(
            "attachment_invalid_structure", "Неверный путь связей OOXML"
        )
    return posixpath.join(parent, name.removesuffix(".rels"))


def _check_internal_target(source: str, target: str) -> None:
    """Нормализует путь без ведущего /, чтобы normpath не поглотил выход за корень."""
    path = unquote(target.split("#", 1)[0].split("?", 1)[0])
    if path.startswith("//") or ":" in path.split("/", 1)[0]:
        raise _external_link()
    if path.startswith("/"):
        path = path[1:]
    else:
        path = posixpath.join(posixpath.dirname(source), path)
    normalized = posixpath.normpath(path)
    if normalized == ".." or normalized.startswith("../"):
        raise _external_link()


def _check_target(source: str, target: str, external: bool) -> None:
    """Проверяет цель до нормализации, включая управляющие символы и обратные слеши."""
    if (
        not target
        or _UNSAFE_TARGET.search(unquote(target))
        or any(c.isspace() for c in target)
    ):
        raise _external_link()
    if not external:
        _check_internal_target(source, target)
    elif not _HYPERLINK_TARGET.match(target):
        raise _external_link()


def scan_relationship(
    source: str,
    links: dict[str, set[str]],
    tag: str,
    attrs: dict[str, str],
) -> None:
    """Проверяет каждую связь и индексирует внешние rId в пределах исходной части."""
    if tag.rpartition("}")[2] != "Relationship":
        return
    kind = attrs.get("Type", "")
    # В URI штатных метаданных слово package входит в пространство имён.
    token = kind.lower().rsplit("/relationships/", 1)[-1]
    if any(mark in token for mark in _MACRO_REL_TYPES):
        raise make_attachment_error(
            "attachment_macro_forbidden", "Запрещённый тип связи OOXML"
        )
    external = attrs.get("TargetMode", "").strip().lower() == "external"
    _check_target(source, attrs.get("Target", ""), external)
    if external:
        rid = attrs.get("Id", "").strip()
        if not kind.endswith(_HYPERLINK_SUFFIX) or not rid:
            raise _external_link()
        links.setdefault(source, set()).add(rid)


def check_link_usage(ids: set[str], tag: str, attrs: dict[str, str]) -> None:
    """Разрешает внешнюю ссылку только как id клика или наведения."""
    hyperlink = tag.rpartition("}")[2] in ("hlinkClick", "hlinkHover")
    for name, value in attrs.items():
        namespace, _, attr = name.rpartition("}")
        # Имя фигуры или другой текст может случайно совпасть с rId.
        if not namespace and attr not in ("id", "link", "embed"):
            continue
        if value.strip() in ids and not (hyperlink and attr == "id"):
            raise _external_link()
