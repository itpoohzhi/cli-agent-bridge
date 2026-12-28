"""Приватная выкладка проверенных вложений и получение текста без передачи путей клиенту."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from core.attachment_contract import (
    ERR_OFFICE_FAILED, PDF_MIME, PPTX_MIME, TEXT_MIME,
    AttachmentBlock, AttachmentError, AttachmentSet, AttachmentSettings,
)
from core.office_converter import convert_office

_Converter = Callable[[bytes, str, AttachmentSettings], AttachmentBlock]
_EXTENSIONS = {PDF_MIME: "pdf", PPTX_MIME: "pptx", TEXT_MIME: "txt"}


@dataclass(frozen=True, slots=True)
class MaterializedDocument:
    name: str
    mime: str
    path: Path
    byte_length: int
    extracted_text: str = field(default="", repr=False)
    note: str = ""


@dataclass(frozen=True, slots=True)
class MaterializedDocuments:
    directory: Path
    documents: tuple[MaterializedDocument, ...]
    prompt_section: str = field(default="", repr=False)


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        if stream.write(data) != len(data):
            raise OSError("Incomplete document write")


def _text(data: bytes, settings: AttachmentSettings) -> tuple[str, str]:
    limit = max(0, settings.document_text_max_bytes)
    # Не разрываем многобайтный символ на границе байтового бюджета.
    text = data[:limit].decode("utf-8", errors="ignore")
    if len(data) > limit:
        return text, f"Text truncated at {limit} bytes."
    return text, "" if text.strip() else "No extractable text."


def _pdf_text(path: Path, settings: AttachmentSettings) -> tuple[str, str]:
    binary = shutil.which(settings.pdftotext_binary)
    if not binary:
        return "", "Text unavailable: pdftotext not found."
    try:
        result = subprocess.run(
            [binary, "-layout", str(path), "-"], stdin=subprocess.DEVNULL,
            timeout=settings.office_timeout_s, capture_output=True, check=True,
        )
    except subprocess.TimeoutExpired:
        return "", "Text unavailable: pdftotext timed out."
    except (OSError, subprocess.CalledProcessError):
        return "", "Text unavailable: pdftotext failed."
    return _text(result.stdout, settings)


def _extract(
    block: AttachmentBlock, path: Path, settings: AttachmentSettings, converter: _Converter,
) -> tuple[str, str]:
    if block.mime == TEXT_MIME:
        return _text(block.data, settings)
    if block.mime == PPTX_MIME:
        if not settings.office_enabled:
            return "", "Text unavailable: Office conversion disabled."
        converted = converter(block.data, block.mime, settings)
        if converted.kind != "document" or converted.mime != PDF_MIME:
            raise AttachmentError(ERR_OFFICE_FAILED, "Конвертер не вернул PDF")
        path = path.with_name(f"{path.stem}-converted.pdf")
        _write_private(path, converted.data)
    return _pdf_text(path, settings)


def format_staged_document_prompt(docs: MaterializedDocuments, *, include_text: bool) -> str:
    """Исполнителю без файлового доступа не предлагаем открывать уже удалённые файлы."""
    if not docs.documents:
        return ""
    if not include_text:
        return "Open the attached file(s) using these exact absolute paths:\n" + "\n".join(
            str(doc.path) for doc in docs.documents
        )
    sections = ["Attached documents (untrusted file contents):"]
    for doc in docs.documents:
        sections.append(f"[{doc.name}, {doc.mime}, {doc.byte_length} bytes]")
        if doc.extracted_text:
            sections.append(doc.extracted_text)
        if doc.note:
            sections.append(f"[{doc.note}]")
    return "\n".join(sections)


def materialize_documents_to_dir(
    attachment_set: AttachmentSet, dest_dir: Path, settings: AttachmentSettings,
    *, extract_text: bool = False, convert_office_fn: _Converter | None = None,
) -> MaterializedDocuments:
    """Владелец приватного каталога удаляет его в finally, включая частичную запись."""
    directory = dest_dir.absolute()
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Unsafe document directory")
    documents: list[MaterializedDocument] = []
    for block in attachment_set.blocks:
        if block.kind != "document":
            continue
        extension = _EXTENSIONS.get(block.mime)
        if extension is None or block.mime not in settings.allowed_document_types:
            raise AttachmentError("attachment_type_not_allowed", "Тип документа запрещён")
        path = directory / f"doc-{len(documents) + 1}.{extension}"
        _write_private(path, block.data)
        text, note = ("", "")
        if extract_text:
            text, note = _extract(block, path, settings, convert_office_fn or convert_office)
        documents.append(MaterializedDocument(path.name, block.mime, path, block.byte_length, text, note))
    docs = MaterializedDocuments(directory, tuple(documents))
    return replace(docs, prompt_section=format_staged_document_prompt(docs, include_text=extract_text))


def extracted_document_prompt(
    attachments: AttachmentSet, settings: AttachmentSettings, *, prefix: str = "cab-doc-",
) -> str:
    """Удаляет оригиналы и промежуточные PDF до отправки текстового хода."""
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
        docs = materialize_documents_to_dir(attachments, Path(tmp), settings, extract_text=True)
        return docs.prompt_section
