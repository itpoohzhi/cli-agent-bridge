from __future__ import annotations

import hashlib
import json
import sys
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from io import BytesIO
from typing import cast
from zipfile import ZipFile, ZipInfo

import pytest

from core import delivery_methods as dm
from core.attachment_admission import AdmissionLease, AttachmentAdmission
from core.attachment_container import inspect_ooxml_container
from core.attachment_container_rels import _override_key
from core.attachment_contract import AttachmentBlock, AttachmentError, AttachmentSet, AttachmentSettings, settings_from_mapping
from core.attachment_history import canonicalize_history
from core.attachment_image import validate_image_bytes
from core.attachment_ingress_parser import parse_attachment_source_blocks
from core.attachment_pdf import inspect_pdf_bytes
from core.attachment_pdf_lex import ArrayState
from core.attachment_validation import validate_attachment_set
from core.office_proc import wrapper_target
from core.stdio_resident.claude_attachment_wire import encode_attachment_block
from core.stdio_resident.claude_turn_wire import encode_user_turn, extract_claude_content_blocks
from scripts.attachment_capability_probe import _part, _pptx, _sample

_ON = AttachmentSettings(enabled=True, inline_enabled=True, documents_enabled=True, office_enabled=True,
                         history_window_enabled=True, heavy_admission_enabled=True)
_INVALID = "attachment_invalid_structure"
_PNG = frozenset({"image/png"})


def _val(raw: Sequence[Mapping[str, object]], settings: AttachmentSettings,
         formats: frozenset[str] = _PNG, role: str = "user") -> AttachmentSet:
    return validate_attachment_set(parse_attachment_source_blocks(raw, role), settings, formats)


def test_settings_strict_scalar_types() -> None:
    defaults = AttachmentSettings()
    direct = settings_from_mapping({"enabled": True, "stdin_full_write_enabled": False})
    assert direct.enabled is True and direct.stdin_full_write_enabled is False
    assert settings_from_mapping({"stdin_full_write_enabled": "0"}).stdin_full_write_enabled is False
    assert settings_from_mapping({"max_images": "abc"}).max_images == defaults.max_images
    assert settings_from_mapping({"max_images": True, "office_timeout_s": True}) == defaults
    assert settings_from_mapping({"max_images": " 42 "}).max_images == 42


@pytest.mark.parametrize("old,new", [(b"WEBP", b"WAVE"), (b"RIFF", b"NOTR")])
def test_webp_needs_both_signatures(old: bytes, new: bytes) -> None:
    mime, data = _sample("webp")
    assert validate_image_bytes(data, mime, _ON).mime == "image/webp"
    with pytest.raises(AttachmentError, match="типу изображения") as error:
        validate_image_bytes(data.replace(old, new, 1), mime, _ON)
    assert error.value.code == _INVALID


@pytest.mark.parametrize("name", ["/abs", "C:drive", "", "a\x00b", r"..\escape", "link"])
def test_unsafe_zip_entry(name: str) -> None:
    buf = BytesIO(_pptx())
    # ZipInfo обрезает имя по NUL, поэтому вставляем его после записи обоих заголовков.
    entry = ZipInfo(name.replace("\x00", "@"))
    if name == "link":
        entry.external_attr = 0o120777 << 16
    with ZipFile(buf, "a") as archive:
        archive.writestr(entry, b"target")
    with pytest.raises(AttachmentError, match="запись архива") as error:
        inspect_ooxml_container(buf.getvalue().replace(b"a@b", b"a\x00b"), dm.PPTX_MIME, _ON)
    assert error.value.code == "attachment_zip_slip"


def test_office_wrapper_requires_bin_sh() -> None:
    assert wrapper_target(BytesIO(b'#!/bin/sh\nexec /bin/true "$@"\n')) == b"/bin/true"
    assert wrapper_target(BytesIO(b'#!/usr/bin/env sh\nexec /bin/true "$@"\n')) is None


@pytest.mark.parametrize("part_name", [
    "/ppt/slides/slide%ZZ.xml", "/ppt/slides/slide1.xml?q=1", "/ppt/slides/slide\x01.xml",
])
def test_override_key_checks_uri_and_decoded_path(part_name: str) -> None:
    assert _override_key("/ppt/slides/slide%31.xml") == "ppt/slides/slide1.xml"
    with pytest.raises(AttachmentError, match="URI PartName") as error:
        _override_key(part_name)
    assert error.value.code == _INVALID


@pytest.mark.parametrize("header", [
    b"<< /Length 3",
    b"<< /Length 99999999 >>",
    pytest.param(b"<< /Length " + b"9" * 5000 + b" >>", id="integer-conversion-limit"),
])
def test_invalid_pdf_stream(header: bytes) -> None:
    prefix = b"%PDF-1.5\n1 0 obj << /Type /Page >>\nendobj\n2 0 obj "
    suffix = b"\nstream\nabc\nendstream\nendobj\n%%EOF"
    assert inspect_pdf_bytes(prefix + b"<< /Length 3 >>" + suffix, _ON).page_count == 1
    with pytest.raises(AttachmentError, match="потока") as error:
        inspect_pdf_bytes(prefix + header + suffix, _ON)
    assert error.value.code == _INVALID


@pytest.mark.parametrize("field,invalid,message", [
    (b"/First 4", b"/First 2 0 R", "Некорректная длина потока или запись xref PDF"),
    (b"/First 4", b"/First /abc", "Некорректная длина потока или запись xref PDF"),
    (b"/Length 21", b"/Length 99999", "Длина потока выходит за границу PDF"),
], ids=["indirect-first", "non-numeric-first", "length-past-eof"])
def test_pdf_object_stream_numeric_fields(field: bytes, invalid: bytes, message: str) -> None:
    pdf = (b"%PDF-1.5\n1 0 obj << /Type /ObjStm /N 1 /First 4 /Length 21 >>\n"
           b"stream\n3 0 << /Type /Page >>\nendstream\nendobj\n%%EOF")
    assert inspect_pdf_bytes(pdf, _ON).page_count == 1
    with pytest.raises(AttachmentError) as error:
        inspect_pdf_bytes(pdf.replace(field, invalid, 1), _ON)
    assert (error.value.code, error.value.http_status, error.value.message) == (_INVALID, 422, message)


def test_pdf_single_flate_requires_one_item() -> None:
    array = ArrayState(b"[/FlateDecode 0]", 1)
    array.add(b"/FlateDecode")
    assert array.single_flate is True
    array.add(b"0")
    assert array.single_flate is False


def test_pdf_object_stream_rejects_duplicate_flate() -> None:
    data = zlib.compress(b"3 0 << /Type /Page >>")
    pdf = (b"%PDF-1.5\n1 0 obj << /Type /ObjStm /N 1 /First 4 /Filter [/FlateDecode] "
           + f"/Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream\nendobj\n%%EOF")
    assert inspect_pdf_bytes(pdf, _ON).page_count == 1
    with pytest.raises(AttachmentError, match="Неподдерживаемый фильтр") as error:
        inspect_pdf_bytes(pdf.replace(b"[/FlateDecode]", b"[/FlateDecode /FlateDecode]", 1), _ON)
    assert error.value.code == _INVALID


@pytest.mark.parametrize("section,message", [
    ("", "Нет подразделов xref"),
    ("0 0\n", "Некорректный диапазон xref"),
    (f"{sys.maxsize} 1\n0000000000 65535 f \n", "Некорректный диапазон xref"),
], ids=["missing", "zero-count", "overflow"])
def test_pdf_xref_requires_valid_subsection(section: str, message: str) -> None:
    pdf = (b"%PDF-1.5\n1 0 obj << /Type /Page >>\nendobj\nxref\n"
           + section.encode() + b"trailer << /Size 2 >>\n%%EOF")
    with pytest.raises(AttachmentError, match=message) as error:
        inspect_pdf_bytes(pdf, _ON)
    assert error.value.code == _INVALID


@pytest.mark.parametrize("block,code,message", [
    (123, _INVALID, "объект"),
    ({"type": "image_url", "image_url": {"url": 123}}, _INVALID, "строка"),
    ({"type": "image_url", "image_url": {"url": "https://example.invalid/x"}}, "attachment_external_url", "URL"),
    ({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "https://example.invalid"}},
     "attachment_external_url", "URL"),
])
def test_invalid_block_or_url(block: object, code: str, message: str) -> None:
    with pytest.raises(AttachmentError, match=message) as error:
        _val([cast(Mapping[str, object], block)], _ON)
    assert error.value.code == code


def test_data_url_must_match_explicit_mime() -> None:
    file = {"file_data": "data:text/plain;base64,YWJj", "mime": "text/plain"}
    valid = _val([{"type": "file", "file": file}], _ON)
    assert valid.blocks[0].data == b"abc"
    with pytest.raises(AttachmentError, match="MIME") as error:
        _val([{"type": "file", "file": {**file, "mime": "application/pdf"}}], _ON)
    assert error.value.code == _INVALID


def _turn(index: int, size: int = 1) -> AttachmentBlock:
    data = str(index).encode() * size
    return AttachmentBlock("document", "text/plain", data, hashlib.sha256(data).hexdigest(), len(data),
                           source_turn=index)


def test_empty_history_is_text_only() -> None:
    plan = canonicalize_history([], [], _ON)
    assert plan.reason == "text_only" and not plan.rebase
    assert plan.active_set.blocks == plan.markers == ()


@pytest.mark.parametrize("window,old,current,kept,evicted", [(1, [1], 2, [2], 1), (3, [0, 1], 3, [3, 1], 0)])
def test_history_window_boundary(window: int, old: list[int], current: int, kept: list[int], evicted: int) -> None:
    history = [_turn(i) for i in old]
    plan = canonicalize_history(history, [_turn(current)], replace(_ON, history_window_turns=window))
    assert [b.source_turn for b in plan.active_set.blocks] == kept
    assert [m.source_turn for m in plan.markers] == [evicted]
    assert plan.evicted_count == 1


@pytest.mark.parametrize("size", [2, 4])
def test_history_budget_keeps_newest_at_exact_limit(size: int) -> None:
    large, small, current = _turn(1, size), _turn(2), _turn(3)
    settings = replace(_ON, history_window_turns=3, history_max_bytes=2)
    plan = canonicalize_history([large, small], [current], settings)
    assert plan.active_set.blocks == (current, small) and plan.active_set.total_bytes == 2
    assert [m.sha256 for m in plan.markers] == [large.sha256]
    assert plan.evicted_count == 1 and "omitted" in plan.markers[0].text


def test_lease_releases_once() -> None:
    calls: list[str] = []
    lease = AdmissionLease(lambda: calls.append("release"))
    lease.release()
    lease.release()
    assert lease.released and calls == ["release"]


def test_refill_ignores_stalled_and_reversed_clock() -> None:
    now = 10.0
    gate = AttachmentAdmission(replace(_ON, heavy_burst=3, heavy_rate_rps=1.0), clock=lambda: now)
    for now, expected in [(10.0, 2), (10.0, 1), (9.0, 0)]:
        with gate.acquire_lease(0, heavy=True):
            assert gate.snapshot()["bucket_tokens"] == expected


def test_zero_heavy_limit_rejects_first_lease() -> None:
    gate = AttachmentAdmission(replace(_ON, heavy_max_inflight=0), clock=lambda: 0.0)
    assert gate.is_heavy_request(0, has_attachments=True)
    assert gate.snapshot()["effective_heavy_cap"] == 0
    with pytest.raises(AttachmentError) as error:
        gate.acquire_lease(0, heavy=True)
    assert (error.value.http_status, error.value.code) == (429, "attachment_capacity_exhausted")
    assert "kind=heavy limit=0 " in error.value.detail
    assert gate.snapshot()["heavy_inflight"] == 0


def test_inline_method_and_protocol() -> None:
    inline = "claude-inline-image"
    assert dm.is_inline_method(inline) is True
    assert dm.is_inline_method("workspace-read") is False
    assert dm.is_inline_method(123) is False
    assert dm.is_method_compatible(inline, "claude-stream-json") is True
    assert dm.is_method_compatible(inline, "acp") is False
    assert dm.is_method_compatible("unknown", "acp") is False

@pytest.mark.parametrize("session_id", ["sid-1", ""])
@pytest.mark.parametrize("bad", [123, {"type": "image", "text": "ignored"}, {"type": "text", "text": 123}])
def test_attachment_wire_filters_invalid_blocks(session_id: str, bad: object) -> None:
    files = _val([_part(*_sample("png"))], _ON)
    context = {"attachment_set": files, "suppress_builtin_tools": True,
               "session_id": session_id, "claude_content_blocks": [bad],
               "cli_argv": ("claude", "--setting-sources", "user", "--strict-mcp-config", "--no-session-persistence", "--tools", "")}
    payload = json.loads(encode_user_turn("fallback", context))
    fallback = {"type": "text", "text": "fallback"}
    assert payload["message"]["content"] == [fallback, encode_attachment_block(files.blocks[0])]
    if session_id:
        assert payload["session_id"] == session_id
    else:
        assert "session_id" not in payload


def test_system_text_filter_and_non_mapping_fallback() -> None:
    text = {"type": "text", "text": "system"}
    parts = [text, {"type": "text", "text": ""}, {"type": "image", "text": "ignored"}]
    system = {"role": "system", "content": parts}
    cached = {"type": "text", "text": "user", "cache_control": {"type": "ephemeral"}}
    user = {"role": "user", "content": [cached]}
    assert extract_claude_content_blocks([system, user], environ={}) == [text, cached]
    assert extract_claude_content_blocks([system, 123, user], environ={}) is None


def test_rejects_two_user_messages() -> None:
    first = {"role": "user", "content": "first"}
    second = {"role": "user", "content": "second"}
    assert extract_claude_content_blocks([first, second]) is None
    cached = {"type": "text", "text": "second", "cache_control": {"type": "ephemeral"}}
    cached_second = {"role": "user", "content": [cached]}
    assert extract_claude_content_blocks([cached_second], environ={}) == [cached]
    assert extract_claude_content_blocks([first, cached_second], environ={}) is None
