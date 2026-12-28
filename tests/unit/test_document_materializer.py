"""Проверки приватных файлов и ограниченного извлечения текста."""
from __future__ import annotations

import shutil
import stat
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from core.attachment_contract import (
    PPTX_MIME, TEXT_MIME, AttachmentError,
    AttachmentSet, AttachmentSettings, settings_from_mapping,
)
from core.attachment_ingress_parser import parse_attachment_source_blocks
from core.attachment_validation import validate_attachment_set
from core.document_materializer import (
    extracted_document_prompt, format_staged_document_prompt, materialize_documents_to_dir,
)
from scripts.attachment_probe_support import _part, _sample

_SETTINGS = AttachmentSettings(enabled=True, documents_enabled=True, office_enabled=True)


def _files(*samples: tuple[str, bytes]) -> AttachmentSet:
    raw = [_part(mime, data) for mime, data in samples]
    return validate_attachment_set(parse_attachment_source_blocks(raw), _SETTINGS, frozenset({"image/png"}))


def test_private_originals_without_extraction(tmp_path: Path) -> None:
    docs = _files(_sample("png"), _sample("pdf"), _sample("pptx"), (TEXT_MIME, b"private"))
    with patch("subprocess.run") as run:
        result = materialize_documents_to_dir(docs, tmp_path / "out", _SETTINGS)
    run.assert_not_called()
    assert stat.S_IMODE(result.directory.stat().st_mode) == 0o700
    assert [doc.name for doc in result.documents] == ["doc-1.pdf", "doc-2.pptx", "doc-3.txt"]
    assert result.prompt_section == format_staged_document_prompt(result, include_text=False)
    assert "private" not in result.prompt_section.splitlines()[0]
    for doc, block in zip(result.documents, docs.blocks[1:], strict=True):
        assert doc.path.is_absolute() and str(doc.path) in result.prompt_section
        assert doc.path.read_bytes() == block.data
        assert doc.byte_length == block.byte_length and doc.mime == block.mime
        assert stat.S_IMODE(doc.path.stat().st_mode) == 0o600
        assert not doc.extracted_text


def test_preexisting_file_and_symlink_are_never_followed(tmp_path: Path) -> None:
    dest = tmp_path / "private"
    dest.mkdir(mode=0o700)
    original = tmp_path / "original"
    original.write_bytes(b"untouched")
    target = dest / "doc-1.txt"
    target.symlink_to(original)
    files = _files((TEXT_MIME, b"new"))
    with pytest.raises(FileExistsError):
        materialize_documents_to_dir(files, dest, _SETTINGS)
    assert original.read_bytes() == b"untouched"
    target.unlink()
    materialize_documents_to_dir(files, dest, _SETTINGS)
    with pytest.raises(FileExistsError):
        materialize_documents_to_dir(files, dest, _SETTINGS)
    alias = tmp_path / "alias"
    alias.symlink_to(dest)
    with pytest.raises(PermissionError):
        materialize_documents_to_dir(files, alias, _SETTINGS)


def test_utf8_truncation_and_environment(tmp_path: Path) -> None:
    settings = settings_from_mapping(
        {"document_text_max_bytes": 100},
        {"BRIDGE_DOCUMENT_TEXT_MAX_BYTES": "3", "BRIDGE_PDFTOTEXT_BINARY": "poppler-custom"},
    )
    assert settings.pdftotext_binary == "poppler-custom"
    files = _files((TEXT_MIME, "Яблоко".encode()))
    result = materialize_documents_to_dir(files, tmp_path, settings, extract_text=True)
    assert result.documents[0].extracted_text == "Я"
    assert "truncated" in result.prompt_section
    assert result.documents[0].path.read_bytes() == "Яблоко".encode()
    assert str(tmp_path) not in result.prompt_section


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="нет pdftotext")
def test_real_pdf_text() -> None:
    assert "CAB71" in extracted_document_prompt(_files(_sample("pdf")), _SETTINGS)


def test_presentation_conversion_and_pdf_text_budget(tmp_path: Path) -> None:
    files = _files(_sample("pptx"))
    pdf = _files(_sample("pdf")).blocks[0]
    settings = replace(_SETTINGS, document_text_max_bytes=3)
    convert = Mock(return_value=pdf)
    with patch("shutil.which", return_value="/tool"), patch("subprocess.run") as run:
        run.return_value.stdout = b"CAB71"
        docs = materialize_documents_to_dir(files, tmp_path, settings, extract_text=True, convert_office_fn=convert)
    convert.assert_called_once_with(files.blocks[0].data, PPTX_MIME, settings)
    path = tmp_path / "doc-1-converted.pdf"
    run.assert_called_once_with(
        ["/tool", "-layout", str(path), "-"], stdin=subprocess.DEVNULL,
        timeout=settings.office_timeout_s, capture_output=True, check=True,
    )
    assert path.read_bytes() == pdf.data and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert docs.documents[0].extracted_text == "CAB" and "truncated" in docs.prompt_section
    assert docs.documents[0].path.read_bytes() == files.blocks[0].data


@pytest.mark.parametrize("reason", ["attachment_zip_slip", "attachment_macro_forbidden", "attachment_zip_bomb"])
def test_conversion_security_failure_propagates(tmp_path: Path, reason: str) -> None:
    files = _files(_sample("pptx"))
    tmp_path = tmp_path / "jobs"
    tmp_path.mkdir()
    with patch("core.document_materializer.convert_office", side_effect=AttachmentError(reason, "rejected")), \
         patch("tempfile.tempdir", str(tmp_path)), pytest.raises(AttachmentError) as error:
        extracted_document_prompt(files, _SETTINGS)
    assert error.value.code == reason and not list(tmp_path.iterdir())


def test_converter_must_return_pdf(tmp_path: Path) -> None:
    files = _files(_sample("pptx"))
    with pytest.raises(AttachmentError, match="PDF"):
        materialize_documents_to_dir(
            files, tmp_path, _SETTINGS, extract_text=True, convert_office_fn=Mock(return_value=files.blocks[0]),
        )


def test_pdf_failures_are_nonfatal_and_sanitized() -> None:
    files = _files(_sample("pdf"))
    with patch("shutil.which", return_value=None):
        assert "not found" in extracted_document_prompt(files, _SETTINGS)
    for exc in (subprocess.TimeoutExpired("private", 1), OSError("private"), subprocess.CalledProcessError(1, "private")):
        with patch("shutil.which", return_value="/tool"), patch("subprocess.run", side_effect=exc):
            text = extracted_document_prompt(files, _SETTINGS)
        assert "unavailable" in text and "private" not in text
