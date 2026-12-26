"""Cycle 3 regression cases for attachment ingress, isolation, wire and probes."""

import errno
import json
import os
import signal
import socket
import struct
import sys
import time
import tracemalloc
import zlib
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from zipfile import ZipFile

import pytest

from core import attachment_ingress_parser as ingress, exec_profile_resident, office_converter as office, office_sandbox as sandbox
from core.attachment_container import _check_local_header, inspect_ooxml_container
from core.attachment_contract import PPTX_MIME, AttachmentError, WritePolicy
from core.attachment_image import validate_image_bytes
from core.attachment_pdf import inspect_pdf_bytes
from core.stdio_resident import full_write, runtime_wire
from core.stdio_resident.claude_attachment_wire import encode_attachment_turn
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.process_io import ResidentProcessHandle
from scripts import attachment_capability_probe as probe, attachment_probe_support as support
from tests.test_attachment_c2_runtime import _FILES, _SAFE
from tests.test_attachment_c2_security import _ON, _deck, _pdf, _rejected, _stream, _webp

@pytest.mark.parametrize("offset,field", [(-1, None), (1, None), (0, 26), (0, 28)], ids=["negative", "past-end", "name", "extra"])
def test_zip_local_bounds(offset: int, field: int | None) -> None:
    data = bytearray(support._pptx())
    with ZipFile(BytesIO(data)) as archive:
        info = archive.infolist()[0]
    info.header_offset = offset * len(data)
    if field is not None:
        struct.pack_into("<H", data, field, 65535)
    with _rejected():
        _check_local_header(bytes(data), info)

def test_zip_forged_central_offset() -> None:
    data = bytearray(support._pptx())
    struct.pack_into("<I", data, data.index(b"PK\x01\x02") + 42, len(data))
    with _rejected():
        inspect_ooxml_container(bytes(data), PPTX_MIME, _ON)

_TYPES = b'<Types><Override PartName="/ppt/slides/slide1.dat" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/></Types>'

def test_disguised_slide_link() -> None:
    name = "ppt/slides/slide1.dat"
    rel = support._rels("hyperlink", "https://example.invalid").replace("Target=", 'TargetMode="External" Target=')
    parts = {"[Content_Types].xml": _TYPES, "ppt/slides/_rels/slide1.dat.rels": rel.encode()}
    with _rejected("attachment_external_link"):
        inspect_ooxml_container(_deck({**parts, name: b'<a:blip xmlns:a="a" xmlns:r="r" r:link="rId1"/>'}), PPTX_MIME, _ON)

@pytest.mark.parametrize("name", ["ppt/drawings/item.vml", "ppt/slides/slide1.dat"])
def test_dtd_in_nonstandard_xml_parts(name: str) -> None:
    with _rejected():
        inspect_ooxml_container(_deck({"[Content_Types].xml": _TYPES, name: b"<!DOCTYPE x><x/>"}), PPTX_MIME, _ON)

def _chunk(tag: bytes, body: bytes) -> bytes:
    return tag + struct.pack("<I", len(body)) + body + bytes(len(body) % 2)

_LOSSLESS = support._sample("webp")[1][12:]
_LOSSY = _chunk(b"VP8 ", b"\0\0\0\x9d\x01\x2a\x01\0\x01\0\0")

@pytest.mark.parametrize("frame", [_LOSSLESS, _LOSSY])
def test_webp_canvas_mismatch(frame: bytes) -> None:
    assert validate_image_bytes(_webp(_chunk(b"VP8X", bytes(10)) + frame), "image/webp", _ON).width == 1
    with _rejected():
        validate_image_bytes(_webp(_chunk(b"VP8X", bytes(4) + b"\1" + bytes(5)) + frame), "image/webp", _ON)

@pytest.mark.parametrize("x,nested", [(0, _chunk(b"JUNK", b"xx")), (0, _LOSSLESS[:-2]), (1, _LOSSLESS)])
def test_webp_anmf_bounds(x: int, nested: bytes) -> None:
    header = _chunk(b"VP8X", b"\2" + bytes(9)) + _chunk(b"ANIM", bytes(6))
    good = _webp(header + _chunk(b"ANMF", bytes(16) + _LOSSLESS))
    assert validate_image_bytes(good, "image/webp", _ON).width == 1
    with _rejected():
        validate_image_bytes(_webp(header + _chunk(b"ANMF", bytes([x]) + bytes(15) + nested)), "image/webp", _ON)

def test_count_before_third_payload() -> None:
    parts = [support._part(*support._sample("png"))] * 2 + [{"type": "image_url", "image_url": "https://example.invalid"}] * 18
    with patch.object(ingress, "_source", wraps=ingress._source) as source, _rejected("attachment_payload_too_large", 413):
        ingress.parse_attachment_source_blocks(parts, settings=replace(_ON, max_images=2))
    assert source.call_count == 2

def test_data_url_limit_before_slice() -> None:
    url = "data:image/png;base64," + "A" * (4 << 20)
    tracing = tracemalloc.is_tracing()
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
        with _rejected("attachment_payload_too_large", 413):
            ingress.parse_attachment_source_blocks([{"type": "image_url", "image_url": url}], settings=replace(_ON, max_image_bytes=3))
        assert tracemalloc.get_traced_memory()[1] - base < len(url) // 8
    finally:
        if not tracing:
            tracemalloc.stop()

def test_sandbox_fork_requires_eperm(tmp_path: Path) -> None:
    assert "process-fork" not in sandbox.build_sandbox_profile(tmp_path)
    if sys.platform == "darwin":
        assert sandbox.verify_sandbox_self_test(_ON, tmp_path.resolve())
    # Exercise the probe up to its next check, without opening a socket.
    for number, expected in ((errno.EPERM, StopIteration), (errno.EACCES, SystemExit)):
        with patch.object(os, "fork", side_effect=OSError(number, "denied")) as fork, \
             patch.object(socket, "socket", side_effect=StopIteration), pytest.raises(expected):
            exec(sandbox._PROBE_SOURCE, {})
        fork.assert_called_once()

def test_recycled_pid_is_not_signalled() -> None:
    tracked: dict[int, str] = {}
    with patch.object(sandbox.subprocess, "check_output", side_effect=["7 5 7 old start", "new start", "7 5 7 new start"]), \
         patch.object(os, "killpg"), patch.object(os, "kill") as kill:
        sandbox._snapshot(5, tracked, 1)
        assert tracked == {7: "old start"}
        sandbox._signal_tree(5, tracked, signal.SIGTERM)
        kill.assert_not_called()
        sandbox._snapshot(5, tracked, 1)
        assert not tracked

@pytest.mark.parametrize("cancelled", [True, False])
def test_after_output_read(tmp_path: Path, cancelled: bool) -> None:
    ids = office._prepare_job(tmp_path, b"deck")
    (tmp_path / "out/in.pdf").write_bytes(b"pdf")
    event, clock = Event(), Mock()
    clock.monotonic.return_value = 1
    def read(size: int) -> bytes:
        if cancelled:
            event.set()
        clock.monotonic.return_value = 1 if cancelled else 2
        return b"pdf"
    with patch.object(os, "fdopen") as opened, patch.object(sandbox, "time", clock), pytest.raises(AttachmentError) as caught:
        opened.return_value.__enter__.return_value.read.side_effect = read
        office._read_output(tmp_path, 3, ids, 2, event)
    opened.return_value.__enter__.return_value.read.assert_called_once_with(4)
    expected = ("client_disconnected", 499, "") if cancelled else ("office_conversion_failed", 422, "timeout")
    assert (caught.value.code, caught.value.http_status, caught.value.detail) == expected

def test_cleanup_error_precedence() -> None:
    cancel, proc = Event(), Mock(pid=5)
    cancel.set()
    with patch.object(os, "killpg"), patch.object(sandbox, "_snapshot", side_effect=OSError), pytest.raises(AttachmentError) as error:
        sandbox.supervise(proc, _ON, time.monotonic() + 1, cancel)
    assert error.value.code == "client_disconnected" and "office_cleanup_failed:phase=snapshot:error=OSError" in error.value.__notes__
    with patch.object(os, "killpg"), patch.object(sandbox, "_leader_exited", return_value=True), patch.object(sandbox, "_snapshot"), \
         patch.object(sandbox, "_wait_gone", side_effect=OSError("cleanup")), pytest.raises(AttachmentError) as caught:
        sandbox.supervise(proc, _ON, time.monotonic() + 1, Event())
    assert isinstance(caught.value.__cause__, OSError) and caught.value.detail == "office_cleanup_failed:phase=wait_gone:error=OSError"

@pytest.mark.parametrize("enabled", [True, False])
def test_frame_limit_before_first_byte(enabled: bool) -> None:
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb", buffering=0) as sink:
        policy = WritePolicy(enabled=enabled, chunk_bytes=2)
        with pytest.raises(full_write.StdioWriteError, match="limit"):
            full_write.write_frame(sink, b"abcd", 3, policy, None)
        full_write.write_frame(sink, b"abc", 3, policy, None)
        sink.close()
        assert source.read() == b"abc"

@pytest.mark.parametrize("cancelled", [True, False])
def test_disabled_full_pipe(cancelled: bool) -> None:
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb"), os.fdopen(writer, "wb", buffering=0) as sink:
        os.set_blocking(writer, False)
        with pytest.raises(BlockingIOError):
            while True:
                os.write(writer, bytes(4096))
        cancel, policy = Event(), WritePolicy(enabled=False, timeout_s=0.1)
        with patch.object(full_write, "_wait_writable", wraps=full_write._wait_writable) as wait, \
             pytest.raises(full_write.StdioWriteError) as exc:
            if cancelled:
                wait.side_effect = lambda *_: cancel.set()
            full_write.write_frame(sink, bytes(4096), 4096, policy, cancel)
        assert wait.called and not exc.value.partial_written
        assert isinstance(exc.value.__cause__, full_write.StdioWriteCancelled if cancelled else full_write.StdioWriteTimeout)

@pytest.mark.parametrize("extra", [{}, {"cli_argv": None}, *({"cli_argv": (*_SAFE, *args)} for args in [
    ("--settings", "{}"), ("--mcp-config", "{}"), ("--plugin-dir", "/tmp"), ("--continue",), ("--resume", "id"), ("--unknown", "x")])])
def test_untrusted_argv(extra: dict[str, object]) -> None:
    with _rejected("zero_canon_required", 403):
        encode_attachment_turn("Q", _FILES, {"suppress_builtin_tools": True, **extra})

def test_spawn_to_attachment_wire(tmp_path: Path) -> None:
    data = {"attachment_set": _FILES, "turn_context": {"cli_argv": _SAFE}}
    envelope = Mock(review_profile="Zero-Canon", identity=Mock(ephemeral=True))
    context = exec_profile_resident._resident_context(Mock(_protocol="claude-stream-json"), data, envelope, "Q")
    assert "cli_argv" not in context
    exe = tmp_path / "echo-stdin"
    exe.write_text("#!/bin/sh\nexec /bin/cat\n")
    exe.chmod(0o700)
    argv = [str(exe), *_SAFE[1:]]
    handle = ResidentProcessHandle.spawn(argv, str(tmp_path), env={})
    try:
        context["cli_argv"] = ("spoofed",)
        runtime_wire._send_turn_input(ClaudeStreamJsonDriver(), handle, "Q", context, 1)
        assert context["cli_argv"] == handle.cli_argv == tuple(argv)
        line = handle.read_stdout_line(5)
        assert line and json.loads(line.line)["message"]["content"][1]["source"]["data"] == "x"
    finally:
        handle.terminate_gracefully(grace_s=0.2)

@pytest.mark.parametrize("enabled", [True, False])
def test_large_stdin_independent_of_stdout(tmp_path: Path, enabled: bool) -> None:
    script = "import sys; print(len(sys.stdin.buffer.readline()), flush=True); input(); print('x' * 4194305)"
    handle = ResidentProcessHandle.spawn([sys.executable, "-IS", "-c", script], str(tmp_path), env={}, max_output_bytes=4_194_304)
    try:
        handle.write(b"x" * ((5 << 20) - 1) + b"\n", policy=WritePolicy(enabled=enabled, chunk_bytes=5 << 20))
        line = handle.read_stdout_line(5)
        assert line and int(line.line) == 5 << 20 and handle.frame_max_bytes == 4_194_304
        handle.write(b"\n")
        with pytest.raises(RuntimeError, match="output_limit_exceeded"):
            handle.read_stdout_line(5)
    finally:
        handle.terminate_gracefully(grace_s=0.2)

_OBJSTM = b"/Type /ObjStm /N 1 /First 4"
_PAGE = b"4 0 << /Type /Page >>"

@pytest.mark.parametrize("separator", [b"\x00stream\n", b"\nstream\x00\n", b"\nstream\x0c\n"])
def test_objstm_whitespace(separator: bytes) -> None:
    def document(body: bytes) -> bytes:
        raw = _stream(zlib.compress(body), _OBJSTM + b" /Filter /FlateDecode")
        return raw.replace(b"\nstream\n", separator, 1)
    assert inspect_pdf_bytes(document(_PAGE), _ON).page_count == 2
    with _rejected():
        inspect_pdf_bytes(document(b"4 0 << /S /Launch >>"), _ON)

@pytest.mark.parametrize("metadata,body", [
    (b"/Type 12 0 R /N 1 /First 4", _PAGE), (b"/Type /XRef", b"x"),
    (b"/N 1 /First 4", b"4 0 << /S /Launch >>"), (_OBJSTM + b" /#44ecodeParms <<>>", _PAGE),
    (b"/Type /ObjStm /First 4", _PAGE), (b"/Type /ObjStm /N 1", _PAGE),
    (b"/Type /ObjStm /N 2 /First 8", b"4 0 4 2 0 1"),
])
def test_pdf_stream_metadata_and_index(metadata: bytes, body: bytes) -> None:
    with _rejected():
        inspect_pdf_bytes(_stream(body, metadata), _ON)

@pytest.mark.parametrize("key,target", [(b"/NA", b"5 0"), (b"/PA", b"5 0"), (b"/A", b"05 00")])
def test_pdf_indirect_action(key: bytes, target: bytes) -> None:
    link = b"5 0 R >>" if key == b"/A" else b"3 0 R >> endobj\n3 0 obj [5 0 R]"
    chain = b"<< " + key + b" " + link + b" endobj\n" + target + b" obj << /S "
    assert inspect_pdf_bytes(_pdf(chain + b"/GoTo >>"), _ON).page_count == 1
    with _rejected():
        inspect_pdf_bytes(_pdf(chain + b"/CustomAction >>"), _ON)

def test_pdf_names_and_comments() -> None:
    assert inspect_pdf_bytes(_stream(_PAGE, b"/N 1 /First 4"), _ON).page_count == 2
    assert inspect_pdf_bytes(_pdf(b"<< /BaseFont /Times#20New#20Roman >>"), _ON).page_count == 1
    with _rejected():
        inspect_pdf_bytes(_pdf(b"<< /#53 /#53ubmitForm >>"), _ON)
    data = _stream(b"x", indirect=True).replace(b"endstream\n", b"endstream % comment\n")
    assert inspect_pdf_bytes(data, _ON).page_count == 1

def test_pdf_depth_is_bounded() -> None:
    start = time.monotonic()
    with _rejected():
        inspect_pdf_bytes(_pdf(b"[" * 100 + b"0" + b"]" * 100), _ON)
    assert time.monotonic() - start < 1

@pytest.mark.parametrize("reject", [True, False])
@pytest.mark.parametrize("missing", ["backend", "binary_sha256", "effort", "model", "conflict", "completion-only"])
def test_probe_identity(missing: str, reject: bool) -> None:
    request = probe._parse(["--case", "png", "--live", "--effort", "high"] + (["--expect-reject"] if reject else []))
    sha = "a" * 64
    doc: dict[str, object] = dict(backend="claude-p", binary_sha256=sha, effort="high", model=request.model, id="chatcmpl-a")
    doc.update({"error": {"code": "zero_canon_required"}} if reject else {"choices": [{"message": {"content": "red"}}]})
    headers = {"x-request-id": "probe-1"}
    def passed() -> bool:
        return probe._decode_response(request, sha, 403 if reject else 200, headers, json.dumps(doc).encode()).passed
    assert passed()
    if missing == "conflict":
        doc["metadata"] = {"request_id": "probe-2"}
    elif missing == "completion-only":
        headers.clear()
    else:
        del doc[missing]
    assert passed() is False

def test_probe_master_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_ATTACHMENTS_ENABLED", "0")
    for flag in ("INLINE_ATTACHMENTS", "DOCUMENTS", "OFFICE"):
        monkeypatch.setenv(f"BRIDGE_CLAUDE_P_{flag}_ENABLED", "1")
    result = support._rollback(support._part(*support._sample("pptx")))
    assert (result.passed, result.status, result.code) == (True, 503, "inline_attachments_disabled")

def test_probe_resident_persistence_canary() -> None:
    with patch.object(runtime_wire, "_send_turn_input", wraps=runtime_wire._send_turn_input) as send:
        result = support._zero_canon(_FILES, probe._parse(["--case", "zero-canon"]))
    send.assert_called_once()
    _, handle, _, context, _ = send.call_args.args
    assert context["attachment_set"] == _FILES and context["cli_argv"] == handle.cli_argv
    assert (result.passed, result.status, result.code, result.canary_hits) == (True, 403, "zero_canon_required", 0)
