"""Cycle 4 regression cases for attachment formats, Office supervision and wire limits."""

import json
import os
import signal
import struct
import subprocess
import tracemalloc
import zlib
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, Mock, call, patch

import pytest

from core import office_converter as office, office_proc, office_sandbox as sandbox
from core.attachment_container import inspect_ooxml_container
from core.attachment_contract import PPTX_MIME, AttachmentError
from core.attachment_image import validate_image_bytes
from core.attachment_pdf import inspect_pdf_bytes
from core.stdio_resident import process_io
from core.stdio_resident.process_io import DEFAULT_FRAME_MAX_BYTES, ResidentProcessHandle
from scripts import attachment_capability_probe as probe
from scripts.attachment_probe_support import _rels
from tests.test_attachment_c2_security import _ON, _TYPES, _deck, _pdf, _rejected, _stream, _webp
from tests.test_attachment_c3_regressions import _LOSSLESS, _LOSSY, _chunk

_XML = "application/xml"
_BINARY = "application/octet-stream"

def _override(name: str, mime: str) -> bytes:
    return f'<Types><Override PartName="/{name}" ContentType="{mime}"/></Types>'.encode()

def test_binary_printer_settings() -> None:
    name = "ppt/printerSettings/printerSettings1.bin"
    mime = "application/vnd.openxmlformats-officedocument.presentationml.printerSettings"
    data = _deck({_TYPES: _override(name, mime), name: b"\0\xff\x80"})
    assert inspect_ooxml_container(data, PPTX_MIME, _ON).slide_count == 1

@pytest.mark.parametrize("suffix", ["bin", "xml"])
def test_link_source_requires_xml_mime(suffix: str) -> None:
    name = f"ppt/slides/slide1.{suffix}"
    rel = _rels("hyperlink", "https://example.invalid").replace("Target=", 'TargetMode="External" Target=')
    parts = {name: b'<hlinkClick id="rId1"/>', f"ppt/slides/_rels/slide1.{suffix}.rels": rel.encode()}
    assert inspect_ooxml_container(_deck({**parts, _TYPES: _override(name, _XML)}), PPTX_MIME, _ON).has_user_hyperlinks
    with _rejected():
        inspect_ooxml_container(_deck({**parts, _TYPES: _override(name, _BINARY)}), PPTX_MIME, _ON)

@pytest.mark.parametrize("key", ['Default Extension="bin"', 'Override PartName="/ppt/slides/slide1.bin"'])
@pytest.mark.parametrize("types", [(_XML, _XML), (_BINARY, _BINARY), (_XML, _BINARY), (_BINARY, _XML)])
def test_duplicate_declarations(key: str, types: tuple[str, str]) -> None:
    entries = "".join(f'<{key} ContentType="{mime}"/>' for mime in types)
    with _rejected():
        inspect_ooxml_container(_deck({_TYPES: f"<Types>{entries}</Types>".encode()}), PPTX_MIME, _ON)

def test_encoded_part_name_selects_xml() -> None:
    types = _override("ppt/slides/slide%31.bin", _XML)
    name = "ppt/slides/slide1.bin"
    assert inspect_ooxml_container(_deck({_TYPES: types, name: b"<x/>"}), PPTX_MIME, _ON).slide_count == 1
    with _rejected():
        inspect_ooxml_container(_deck({_TYPES: types, name: b"<!DOCTYPE x><x/>"}), PPTX_MIME, _ON)

_ALPHA = _chunk(b"ALPH", b"\0\xff")

@pytest.mark.parametrize("nested,valid", [
    (_LOSSY + _LOSSLESS, False), (_ALPHA * 2 + _LOSSY, False), (_LOSSY + _ALPHA, False),
    (_ALPHA + _LOSSLESS, False), (_ALPHA + _LOSSY, True), (_LOSSLESS, True),
], ids=["two-streams", "two-alpha", "late-alpha", "alpha-vp8l", "alpha-vp8", "vp8l"])
def test_anmf_bitstream_order(nested: bytes, valid: bool) -> None:
    header = _chunk(b"VP8X", b"\x12" + bytes(9)) + _chunk(b"ANIM", bytes(6))
    data = _webp(header + _chunk(b"ANMF", bytes(16) + nested))
    if valid:
        assert validate_image_bytes(data, "image/webp", _ON).width == 1
    else:
        with _rejected():
            validate_image_bytes(data, "image/webp", _ON)

def test_sandbox_signals_only_group() -> None:
    cancel = Event()
    with patch.object(cancel, "wait", side_effect=lambda _: cancel.set()), \
         patch.object(sandbox, "_leader_exited", side_effect=[False, False, False, True]), \
         patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected ps")) as ps, \
         patch.object(os, "kill") as kill, patch.object(os, "killpg") as group, _rejected("client_disconnected", 499):
        sandbox.supervise(Mock(pid=5), _ON, float("inf"), cancel, sandboxed=True)
    ps.assert_not_called()
    kill.assert_not_called()
    assert group.call_args_list == [call(5, signal.SIGTERM), call(5, signal.SIGKILL)]

@pytest.mark.parametrize("row,expected", [("501 old start", True), ("502 old start", False), ("501 new start", False)])
def test_process_identity(row: str, expected: bool) -> None:
    with patch.object(os, "geteuid", return_value=501), patch.object(subprocess, "check_output", return_value=row) as ps:
        assert sandbox._matches(7, "old start", float("inf")) is expected
    assert ps.call_args.args[0][-1] == "uid=,lstart="

def test_bounded_command_cancel_during_poll() -> None:
    cancel, proc = Event(), MagicMock(pid=5)
    proc.returncode = None

    def poll(*args: object) -> tuple[list[object], ...]:
        assert not cancel.is_set(), "polled again after cancellation"
        cancel.set()
        return ([], [], [])

    with patch.object(subprocess, "Popen", return_value=proc), patch.object(os, "set_blocking"), \
         patch.object(office_proc.select, "select", side_effect=poll) as select, patch.object(os, "killpg") as group, \
         _rejected("client_disconnected", 499):
        sandbox.run_bounded_command(["/bin/ps"], float("inf"), cancel, _ON.stdin_poll_slice_s)
    assert select.call_args.args[-1] == _ON.stdin_poll_slice_s
    group.assert_called_once_with(5, signal.SIGKILL)
    assert proc.wait.call_count == 1
    assert 0.0 < proc.wait.call_args.kwargs["timeout"] <= _ON.stdin_poll_slice_s

@pytest.mark.parametrize("phase", ["snapshot", "wait"])
def test_cleanup_timeout_note(phase: str) -> None:
    cancel, proc = Event(), Mock(pid=5)
    cancel.set()
    timeout = subprocess.TimeoutExpired(phase, 1)
    proc.wait.side_effect = timeout if phase == "wait" else None
    with patch.object(office_proc, "defer_reap"), \
         patch.object(sandbox, "_snapshot", side_effect=timeout if phase == "snapshot" else None), \
         patch.object(sandbox, "_leader_exited", return_value=True), patch.object(os, "killpg"), pytest.raises(AttachmentError) as exc:
        sandbox.supervise(proc, _ON, float("inf"), cancel)
    kind = "escalated" if phase == "snapshot" else "failed"
    assert exc.value.code == "client_disconnected"
    assert exc.value.__notes__ == [f"office_cleanup_{kind}:phase={phase}:error=TimeoutExpired"]

def test_short_snapshot_budget_escalates() -> None:
    proc = Mock(pid=5)
    with patch.object(sandbox, "time") as clock, patch.object(sandbox, "_leader_exited", return_value=True), \
         patch.object(subprocess, "check_output", side_effect=subprocess.TimeoutExpired("ps", 1)) as ps, \
         patch.object(os, "killpg") as group:
        clock.monotonic.return_value = 0
        sandbox.supervise(proc, replace(_ON, stdin_kill_grace_s=0.1), 1, Event())
    assert 0 < ps.call_args.kwargs["timeout"] < 1
    group.assert_called_once_with(5, signal.SIGKILL)
    proc.wait.assert_called_once()

@pytest.mark.parametrize("name,padding", [("soffice.wrapper.sh", 0), ("custom.wrapper.sh", 4097)])
def test_custom_office_wrapper(tmp_path: Path, name: str, padding: int) -> None:
    target, wrapper = tmp_path / "custom soffice", tmp_path / name
    target.touch(mode=0o700)
    wrapper.write_text(f'#!/bin/sh\n#{"x" * padding}\nexec "{target}" "$@"\n')
    wrapper.chmod(0o700)
    assert office._resolve_office_binary(str(wrapper)) == str(target)

_STDIN = ((_ON.max_total_attachment_bytes + 2) // 3) * 4 + DEFAULT_FRAME_MAX_BYTES

@pytest.mark.parametrize("size", [_STDIN, _STDIN + 1, 32 << 20])
def test_stdin_frame_boundary(size: int) -> None:
    sink = BytesIO()
    with patch.dict(os.environ, clear=True), patch.object(process_io, "get_process_start_time"):
        handle = ResidentProcessHandle(Mock(pid=5, stdin=sink))
    assert handle._stdin_max_bytes == _STDIN == 272_629_760
    frame = b"x" * size
    if size <= _STDIN:
        handle.write(frame)
        assert sink.getvalue() == frame
    else:
        with pytest.raises(process_io.StdioWriteError, match="limit"):
            handle.write(frame)
        assert sink.getvalue() == b""

@pytest.mark.parametrize("output", [1024, 4096])
@pytest.mark.parametrize("body", [_ON.max_body_bytes, 128 << 20])
def test_stdin_independent_limits(output: int, body: int) -> None:
    with patch.dict(os.environ, BRIDGE_STDIO_MAX_TURN_OUTPUT_BYTES=str(output), clear=True), \
         patch.object(process_io, "settings_from_mapping", return_value=replace(_ON, max_body_bytes=body)), \
         patch.object(process_io, "get_process_start_time"):
        handle = ResidentProcessHandle(Mock(pid=5))
    assert handle.frame_max_bytes == output and handle._stdin_max_bytes == _STDIN

@pytest.mark.parametrize("total", [7, 8, 9])
def test_stdin_base64_rounding(total: int) -> None:
    settings = replace(_ON, max_total_attachment_bytes=total)
    with patch.dict(os.environ, clear=True), patch.object(process_io, "get_process_start_time"), \
         patch.object(process_io, "settings_from_mapping", return_value=settings):
        assert ResidentProcessHandle(Mock(pid=5))._stdin_max_bytes == 12 + DEFAULT_FRAME_MAX_BYTES

@pytest.mark.parametrize("env,limits,expected", [
    ("101", {}, 101), ("", {"stdin_max_bytes": 202}, 202), ("101", {"stdin_max_bytes": 202}, 202),
])
def test_stdin_override_skips_settings(env: str, limits: dict[str, int], expected: int) -> None:
    with patch.dict(os.environ, BRIDGE_STDIO_STDIN_MAX_BYTES=env), patch.object(process_io, "get_process_start_time"), \
         patch.object(process_io, "settings_from_mapping") as settings:
        assert ResidentProcessHandle(Mock(pid=5), **limits)._stdin_max_bytes == expected
    settings.assert_not_called()

def _flate_object(number: int, attributes: bytes, payload: bytes) -> bytes:
    data = zlib.compress(payload)
    header = b"%d 0 obj\n<< %s /Filter /FlateDecode /Length %d >>\nstream\n"
    return header % (number, attributes, len(data)) + data + b"\nendstream\nendobj\n"

def _png_up(rows: list[bytes]) -> bytes:
    previous = bytes(len(rows[0]))
    encoded = bytearray()
    for row in rows:
        encoded.append(2)
        encoded.extend((a - b) & 255 for a, b in zip(row, previous, strict=True))
        previous = row
    return bytes(encoded)

def _xref_pdf(png: bool, fault: str = "") -> bytes:
    header = b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n"
    catalog = b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    pages = b"2 0 obj\n<< /Type /Pages /Kids [4 0 R] /Count 1 >>\nendobj\n"
    page = b"4 0 << /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Resources <<>> >>"
    objects = _flate_object(3, b"/Type /ObjStm /N 1 /First 4", page)
    prefix = header + catalog + pages + objects
    offset = len(prefix)
    # /W [1 4 2] encodes the entry type, byte offset or ObjStm number, and generation or index.
    row = struct.Struct(">BIH").pack
    rows = [
        row(0, 0, 65535), row(1, len(header) + int(fault == "bad_offset"), 0),
        row(1, len(header + catalog), 0), row(1, len(header + catalog + pages), 0),
        row(3 if fault == "bad_type" else 2, 9 if fault == "missing_stm" else 3, 0), row(1, offset, 0),
    ]
    attrs = b"/Type /XRef /Size 6 /Root 1 0 R /W [1 4 2] /Index [0 6]"
    if fault == "bad_w":
        attrs = attrs.replace(b"[1 4 2]", b"[1 6]")
    if fault == "bad_idx":
        attrs = attrs.replace(b"[0 6]", b"[0 6 6 0]")
    if png:
        attrs += b" /DecodeParms << /Predictor 12 /Columns 7 >>"
        if fault == "bad_predictor":
            attrs = attrs.replace(b"/Predictor 12", b"/Predictor 11")
    xref = _flate_object(5, attrs, _png_up(rows) if png else b"".join(rows))
    start = offset + int(fault == "bad_startxref")
    return prefix + xref + b"startxref\n%d\n%%%%EOF\n" % start

@pytest.mark.parametrize("png", [False, True], ids=["flate", "png-up"])
def test_pdf_xref_stream(png: bool) -> None:
    assert inspect_pdf_bytes(_xref_pdf(png), _ON).page_count == 1

@pytest.mark.parametrize("fault", [
    "bad_type", "missing_stm", "bad_offset", "bad_predictor", "bad_w", "bad_idx", "bad_startxref",
])
def test_corrupt_xref_stream(fault: str) -> None:
    data = _xref_pdf(fault == "bad_predictor", fault)
    with _rejected():
        inspect_pdf_bytes(data, _ON)

_URI = b"<< /S /URI /URI (https://example.invalid) >>"

@pytest.mark.parametrize("key", [b"/NA", b"/PA", b"/Next"])
def test_automatic_uri_rejected(key: bytes) -> None:
    with _rejected():
        inspect_pdf_bytes(_pdf(b"<< " + key + b" " + _URI + b" >>"), _ON)

def test_transitive_uri_rejected() -> None:
    chain = b"<< /A << /S /GoTo /Next 10 0 R >> >> endobj\n10 0 obj "
    assert inspect_pdf_bytes(_pdf(chain + b"<< /S /GoTo >>"), _ON).page_count == 1
    with _rejected():
        inspect_pdf_bytes(_pdf(chain + _URI), _ON)

def test_clickable_uri_allowed() -> None:
    assert inspect_pdf_bytes(_pdf(b"<< /A " + _URI + b" >>"), _ON).has_user_hyperlinks

def test_flat_pdf_array_memory() -> None:
    data = _pdf(b"[" + b"12345 " * 10_000 + b"]")
    tracing = tracemalloc.is_tracing()
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        info = inspect_pdf_bytes(data, _ON)
        peak = tracemalloc.get_traced_memory()[1] - baseline
        assert info.page_count == 1
        assert peak < 64 * 1024  # Less than a list of 10,000 pointers alone.
    finally:
        if not tracing:
            tracemalloc.stop()

@pytest.mark.parametrize("payload", [b"9 %\n0 obj", b"startxref\n0\n%%EOF", b"startxref %\n0\n%%EOF"])
def test_spoofed_pdf_boundaries_in_stream(payload: bytes) -> None:
    with _rejected():
        inspect_pdf_bytes(_stream(payload), _ON)

def test_startxref_cannot_point_to_page() -> None:
    data = _pdf(b"null")
    target = data.index(b"1 0 obj")
    with _rejected():
        inspect_pdf_bytes(data.replace(b"%%EOF", b"startxref\n%d\n%%%%EOF" % target), _ON)

@pytest.mark.parametrize("case", ["missing", "conflict", "header-conflict", "match"])
def test_probe_body_model(case: str) -> None:
    request = probe._parse(["--case", "png", "--live", "--effort", "high"])
    sha = "a" * 64
    headers = {"x-request-id": "probe-1", "x-bridge-model": request.model}
    if case == "header-conflict":
        headers["x-bridge-model"] = "other"
    doc: dict[str, object] = dict(backend="claude-p", binary_sha256=sha, effort="high", id="chatcmpl-a",
                                  choices=[{"message": {"content": "red"}}])
    if case != "missing":
        doc["model"] = "other" if case == "conflict" else request.model
    result = probe._decode_response(request, sha, 200, headers, json.dumps(doc).encode())
    assert result.passed is (case == "match")
