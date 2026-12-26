"""Cycle 5 regressions for OOXML types, Office cleanup, stdin and PDF inspection."""

import os
import signal
import subprocess
import tracemalloc
import zlib
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event
from time import perf_counter
from unittest.mock import ANY, Mock, call, patch

import pytest

from core import office_converter, office_proc, office_sandbox
from core.attachment_container import inspect_ooxml_container
from core.attachment_container_rels import ContentTypeMap, _is_xml_content_type
from core.attachment_contract import PPTX_MIME, AttachmentError, AttachmentSettings
from core.attachment_pdf import inspect_pdf_bytes
from core.attachment_pdf_xref import _frames
from core.stdio_resident import process_io
from scripts.attachment_probe_support import _rels
from tests.test_attachment_c2_security import _ON, _TYPES, _deck, _pdf, _rejected, _stream
from tests.test_attachment_c4_regressions import _URI, _flate_object, _override, _xref_pdf

_OFFICE = "application/vnd.openxmlformats-officedocument."
_VML = _OFFICE + "vmlDrawing"

@pytest.mark.parametrize("suffix", ["dat", "vml"])
def test_vml_declaration_requires_xml_checks(suffix: str) -> None:
    name = f"ppt/drawings/drawing1.{suffix}"
    types = ContentTypeMap()
    types.scan("Override", {"PartName": "/" + name, "ContentType": _VML})
    assert types.is_xml(name) and types.has_xml_declaration(name)
    parts = {_TYPES: _override(name, _VML), name: b"<!DOCTYPE xml><xml/>"}
    with _rejected():
        inspect_ooxml_container(_deck(parts), PPTX_MIME, _ON)

def test_vml_clickable_link() -> None:
    name = "ppt/drawings/drawing1.vml"
    rel = _rels("hyperlink", "https://example.invalid").replace("Target=", 'TargetMode="External" Target=')
    drawing = b'<xml xmlns:v="urn:schemas-microsoft-com:vml"><v:shape><hlinkClick id="rId1"/></v:shape></xml>'
    parts = {_TYPES: _override(name, _VML), name: drawing, "ppt/drawings/_rels/drawing1.vml.rels": rel.encode()}
    assert inspect_ooxml_container(_deck(parts), PPTX_MIME, _ON).has_user_hyperlinks

@pytest.mark.parametrize("kind", ["oleObject", "spreadsheetml.sheet", "printerSettings", "presentationml.printerSettings"])
def test_binary_office_types_are_not_xml(kind: str) -> None:
    assert not _is_xml_content_type(_OFFICE + kind)

@pytest.fixture
def reaper_thread() -> Iterator[Mock]:
    with patch.multiple(office_proc, _deferred=[], _reserved=0, _reaper_thread=None), \
         patch.object(office_proc, "_reaper_wake") as wake, patch.object(office_proc.threading, "Thread") as thread:
        wake.wait.side_effect = AssertionError("unexpected reaper retry")
        thread.return_value.is_alive.return_value = True
        yield thread

def test_office_cleanup_defers_once_at_deadline(reaper_thread: Mock) -> None:
    grace, proc = _ON.stdin_kill_grace_s, Mock(pid=5, returncode=None, **{"poll.side_effect": [None, 0]})
    proc.wait.side_effect = subprocess.TimeoutExpired("soffice", grace / 2)
    with patch.object(office_sandbox, "time", spec=["monotonic"]) as clock, patch.object(office_proc, "time", clock), \
         patch.object(office_sandbox, "_leader_exited", return_value=False), patch.object(os, "killpg") as kill, \
         patch.object(office_proc, "defer_reap", wraps=office_proc.defer_reap) as handoff:
        clock.monotonic.side_effect = lambda: (grace / 2 if call(proc.pid, signal.SIGTERM) in kill.call_args_list else 0) + sum(
            c.kwargs["timeout"] for c in proc.wait.call_args_list)
        with office_proc.office_reaper_slot(), pytest.raises(AttachmentError) as error:
            office_sandbox._stop_group(proc, _ON, None)
        assert error.value.detail == "office_cleanup_failed:phase=wait:error=TimeoutExpired"
        assert (clock.monotonic(), proc.wait.call_count) == (grace, 1)
        assert (handoff.call_args_list, office_proc._deferred) == ([call(proc)], [proc])
        assert (reaper_thread.call_count, reaper_thread.return_value.start.call_args_list) == (1, [call()])
        job = reaper_thread.call_args.kwargs
        job["target"](*job["args"])
        assert proc.method_calls == [call.wait(timeout=grace / 2), call.poll(), call.poll()]
        assert not office_proc._deferred and office_proc._reaper_thread is None

@pytest.mark.parametrize("limit", [1, 10])
def test_office_reaper_preserves_timeout(reaper_thread: Mock, limit: int) -> None:
    procs = [Mock(pid=i + 5, returncode=None, **{"poll.return_value": None}) for i in range(limit)]
    with patch.dict(os.environ, BRIDGE_OFFICE_REAPER_MAX_PENDING=str(limit)):
        for proc in procs:
            proc.wait.side_effect = timeout = subprocess.TimeoutExpired("soffice", 0)
            with office_proc.office_reaper_slot(), patch.object(office_proc, "kill_group", proc.kill_group):
                assert pytest.raises(subprocess.TimeoutExpired, office_proc.reap_leader, proc, 0).value is timeout
            assert proc.method_calls == [call.wait(timeout=0), call.kill_group(proc.pid, signal.SIGKILL), call.poll()]
    assert (office_proc._deferred, office_proc._reserved, office_proc._reaper_thread) == (procs, 0, reaper_thread.return_value)
    assert reaper_thread.call_count == 1 and reaper_thread.return_value.start.call_args_list == [call()]

@pytest.mark.parametrize("slot,reason", [(False, "office_reaper_slot_missing"), (True, "office_deferred_reaper_start_failed")])
def test_office_defer_reap_errors(reaper_thread: Mock, slot: bool, reason: str) -> None:
    proc, other = (Mock(pid=i, returncode=None, **{"poll.return_value": None}) for i in (5, 6))
    with patch.object(office_proc, "kill_group", proc.kill_group), office_proc.office_reaper_slot() if slot else nullcontext():
        reaper_thread.return_value.is_alive.return_value = not slot
        reaper_thread.return_value.start.side_effect = RuntimeError("can't restart thread") if slot else None
        pytest.raises(RuntimeError, office_proc.defer_reap, proc).match(f"^{reason}$")
        assert office_proc._deferred == ([proc] if slot else []) and (not slot or office_proc._reaper_thread is None)
        assert (office_proc._reserved, proc.method_calls) == (0, [call.kill_group(proc.pid, signal.SIGKILL), call.poll()])
        if not slot:
            with office_proc.office_reaper_slot():
                office_proc.defer_reap(other)
                office_proc.defer_reap(other)
                pytest.raises(RuntimeError, office_proc.defer_reap, proc).match("^office_reaper_slot_missing$")
                assert (office_proc._deferred, office_proc._reserved) == ([other], 0)
            with patch.object(office_proc, "_defer_lock") as lock:
                lock.__enter__.side_effect = office_proc._deferred.clear
                other.poll = Mock(side_effect=lambda: None if office_proc._deferred else 0)
                office_proc.defer_reap(other)
                assert (other.poll.call_count, office_proc._deferred, office_proc._reserved) == (1, [], 0)

def test_office_reaper_skips_reaped_pid(reaper_thread: Mock) -> None:
    with patch.object(office_proc, "kill_group") as kill:
        office_proc.defer_reap(Mock(pid=5, returncode=0, **{"poll.return_value": 0}))
        assert not kill.called and not reaper_thread.called

@pytest.mark.parametrize("case", ["soffice", "probe", "full", "mismatch"])
def test_office_reaper_refuses_before_spawn(reaper_thread: Mock, case: str) -> None:
    probe, full, mismatch = case in {"probe", "mismatch"}, case == "full", case == "mismatch"
    run, args = (office_sandbox.verify_sandbox_self_test, (_ON, Path("/job"))) if probe else (
        office_converter._run_soffice, (_ON, Path("/job"), Mock(**{"is_set.return_value": False}), float("inf")))
    command, supervise = Mock(return_value=""), Mock(wraps=office_sandbox.supervise)
    with patch.dict(os.environ, BRIDGE_OFFICE_REAPER_MAX_PENDING="1"), patch("tempfile.NamedTemporaryFile"), \
         patch.multiple(office_converter, _soffice_argv=Mock(), supervise=supervise, run_bounded_command=command), \
         patch.multiple(office_sandbox, _probe_argv=Mock(return_value=["probe"]), _ps=command, run_bounded_command=command,
                        supervise=supervise, _leader_exited=Mock(side_effect=[probe, True, True] * 2)), \
         patch.multiple(os, killpg=Mock(), set_blocking=Mock()), patch.object(subprocess, "Popen") as spawn:
        proc, start = spawn.return_value, reaper_thread.return_value.start
        start.side_effect = None if full else [RuntimeError("arbitrary OS diagnostic"), None]
        if full:
            proc.returncode, proc.poll.return_value, proc.wait.side_effect = None, None, subprocess.TimeoutExpired("soffice", 0)
            assert (pytest.raises(AttachmentError, run, *args).value.code, office_proc._deferred) == ("office_conversion_failed", [proc])
            spawn.reset_mock(return_value=True)
        failures = {"soffice": [(1, "start_failed", 1)], "full": [(1, "queue_full", 1)]}
        for limit, reason, starts in failures.get(case, [(1, "queue_full", 0), (2, "start_failed", 1)]):
            os.environ["BRIDGE_OFFICE_REAPER_MAX_PENDING"] = str(limit)
            error = pytest.raises(AttachmentError, run, *args).value
            assert (error.code, error.detail) == ("office_conversion_failed", f"office_deferred_reaper_{reason}")
            assert (spawn.called, office_proc._reserved, start.call_args_list) == (False, 0, [call()] * starts)
        proc.poll.return_value = spawn.return_value.returncode = 0
        spawn.return_value.args, spawn.return_value.stdout.read.return_value = [case], office_sandbox._PROBE_OK
        assert pytest.raises(AttachmentError, run, *args).value.detail == "unexpected command" if mismatch else run(*args) is (True if probe else None)
        assert supervise.call_args_list == ([call(proc, _ON, ANY, ANY)] if mismatch else
                                            [call(ANY, _ON, ANY if probe else float("inf"), ANY, sandboxed=True)] * (1 + full))
        assert (spawn.call_count, start.call_count, command.call_count, office_proc._reserved, office_proc._deferred) == (1, 2 - full, int(mismatch), 0, [])

@pytest.mark.parametrize("limit,count", [(1, 1), (2, 1), (2, 2)])
def test_nested_reaper_slots(reaper_thread: Mock, limit: int, count: int) -> None:
    office, ps = (Mock(pid=i, returncode=None, **{"poll.side_effect": [None, 0]}) for i in (5, 6))
    office.wait.side_effect = ps.wait.side_effect = subprocess.TimeoutExpired("wait", 0)
    def spawn_ps(*args: object, **kwargs: object) -> Mock:
        assert office_proc._reserved == 2
        return ps
    expected = [ps, office][-limit:]
    with patch.dict(os.environ, BRIDGE_OFFICE_REAPER_MAX_PENDING=str(limit)), patch.object(os, "killpg") as kill, \
         patch("subprocess.Popen", side_effect=spawn_ps) as spawn, patch.object(office_sandbox, "read_stdout", side_effect=subprocess.TimeoutExpired("ps", 0)):
        with office_proc.office_reaper_slot(count):
            assert office_proc._reserved == count
            full = pytest.raises(RuntimeError, match="^office_deferred_reaper_queue_full$")
            with full if limit == 1 else pytest.raises(subprocess.TimeoutExpired):
                office_sandbox.run_bounded_command(["/bin/ps"], float("inf"), Event(), _ON.stdin_poll_slice_s)
            assert (spawn.call_count, office_proc._reserved, office_proc._deferred) == (limit - 1, 1, expected[:-1])
            pytest.raises(subprocess.TimeoutExpired, office_proc.reap_leader, office, 0)
            assert office_proc._reserved == 0
        assert (office_proc._reserved, office_proc._deferred) == (0, expected)
        assert all(call(proc.pid, signal.SIGKILL) in kill.call_args_list for proc in expected)
        office_proc._run_reaper()
        assert not office_proc._deferred and office_proc._reaper_thread is None

def test_bounded_command_releases_slot(reaper_thread: Mock) -> None:
    with patch("subprocess.Popen", side_effect=[OSError, Mock()]), patch.object(office_sandbox, "read_stdout", return_value="ok"):
        pytest.raises(OSError, office_sandbox.run_bounded_command, ["ps"], float("inf"), Event(), _ON.stdin_poll_slice_s)
        assert office_proc._reserved == 0 and reaper_thread.return_value.start.call_count == 1
        assert office_sandbox.run_bounded_command(["ps"], float("inf"), Event(), _ON.stdin_poll_slice_s) == "ok"
        assert office_proc._reserved == 0 and not office_proc._deferred

@pytest.mark.parametrize("command,expected", [
    (b"'/path with spaces/soffice' \"$@\"", b"/path with spaces/soffice"),
    (b'exec /opt/bin/soffice "$@"', b"/opt/bin/soffice"),
    (b'/path with space "$@"', None), (b'exec "/opt/$VAR/soffice" "$@"', None)])
def test_wrapper_literal_path(command: bytes, expected: bytes | None) -> None:
    assert office_proc.wrapper_target(BytesIO(b"#!/bin/sh\n" + command + b"\n")) == expected

def test_wrapper_unterminated_shebang() -> None:
    # The old bounded readline split a single line into a shebang and a command.
    script = b"#!/bin/sh".ljust(64) + b'exec /opt/bin/soffice "$@"\n'
    assert office_proc.wrapper_target(BytesIO(script)) is None

def _stdin_budget(settings: AttachmentSettings, **env: str) -> int:
    with patch.dict(os.environ, env, clear=True), patch.object(process_io, "get_process_start_time"), \
         patch.object(process_io, "settings_from_mapping", return_value=settings):
        return process_io.ResidentProcessHandle(Mock(pid=5))._stdin_max_bytes

def test_stdin_budget_independent_of_chunk_body_and_output() -> None:
    budget = _stdin_budget(_ON)
    assert _stdin_budget(replace(_ON, stdin_chunk_bytes=17)) == budget
    assert _stdin_budget(replace(_ON, max_body_bytes=128 << 20)) == budget
    assert _stdin_budget(_ON, BRIDGE_STDIO_MAX_TURN_OUTPUT_BYTES="8192") == budget
    assert _stdin_budget(replace(_ON, max_total_attachment_bytes=0)) == process_io.DEFAULT_FRAME_MAX_BYTES == 4_194_304

def test_stdin_override_bypasses_settings() -> None:
    with patch.dict(os.environ, BRIDGE_STDIO_STDIN_MAX_BYTES="12345", clear=True), \
         patch.object(process_io, "get_process_start_time"), patch.object(process_io, "settings_from_mapping") as settings:
        assert process_io.ResidentProcessHandle(Mock(pid=5))._stdin_max_bytes == 12345
        settings.assert_not_called()

@pytest.mark.parametrize("literal", [True, False], ids=["literal", "stream"])
@pytest.mark.parametrize("token,count", [(b"1%", 100_000), (b"startxref%", 20_000), (b"endstream%", 20_000)])
def test_pdf_comment_scan(literal: bool, token: bytes, count: int) -> None:
    payload = token * count
    data = _pdf(b"(" + payload + b")") if literal else _stream(payload)
    start = perf_counter()
    info = inspect_pdf_bytes(data, _ON)
    assert perf_counter() - start < 0.5
    assert info.page_count == 1

def test_pdf_comment_cannot_hide_object_header() -> None:
    with _rejected():
        inspect_pdf_bytes(_stream(b"9 %\n0 obj"), _ON)

@pytest.mark.parametrize("stream", [False, True], ids=["table", "stream"])
def test_linearized_pdf_startxref(stream: bool) -> None:
    header = b"%PDF-1.5\n1 0 obj << /Linearized 1 /N 1 >> endobj\n"
    offset = header.index(b"1 0 obj")
    section = b"xref\n1 1\n%010d 00000 n \ntrailer << /Size 4 /Prev 0000000000 >>\n" % offset
    if stream:
        attrs = b"/Type /XRef /Size 4 /Index [1 1] /W [1 1 1] /Prev 0000000000"
        section = _flate_object(3, attrs, bytes([1, offset, 0]))
    first = header + section + b"startxref\n0\n%%EOF\n"
    page = b"2 0 obj << /Type /Page >> endobj\n"
    main = b"xref\n2 1\n%010d 00000 n \ntrailer << /Size 4 >>\n" % len(first)
    # Keep offsets stable when linking the first-page section to the main table.
    body = first.replace(b"/Prev 0000000000", b"/Prev %010d" % (len(first) + len(page))) + page + main
    final = b"startxref\n%d\n%%%%EOF" % len(header)
    assert inspect_pdf_bytes(body + final, _ON).page_count == 1
    with _rejected():
        inspect_pdf_bytes(body + b"startxref\n0\n%%EOF", _ON)
    with _rejected():
        inspect_pdf_bytes(body.replace(b"startxref\n0", b"startxref\n1") + final, _ON)

def test_hybrid_pdf_empty_xref_subsection() -> None:
    prefix, footer = _xref_pdf(False).rsplit(b"startxref\n", 1)
    offset = int(footer.splitlines()[0])
    table = b"xref\n0 0\ntrailer << /Size 6 /Root 1 0 R /XRefStm %d >>\n"
    final = b"startxref\n%d\n%%%%EOF" % len(prefix)
    assert inspect_pdf_bytes(prefix + table % offset + final, _ON).page_count == 1
    with _rejected():
        inspect_pdf_bytes(prefix + table % (offset + 1) + final, _ON)

@contextmanager
def _peak_below(limit: int) -> Iterator[None]:
    tracing = tracemalloc.is_tracing()
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        yield
        assert tracemalloc.get_traced_memory()[1] - baseline < limit
    finally:
        if not tracing:
            tracemalloc.stop()

def test_pdf_xref_rejects_bad_offset_before_inflating_entire_stream() -> None:
    size = _ON.max_pdf_objstm_bytes - 1
    attrs = b"/Type /XRef /Size %d /W [0 1 0] /Filter /FlateDecode" % size
    data = _stream(zlib.compress(bytes(size)), attrs)
    with _peak_below(2_000_000), pytest.raises(AttachmentError, match="вне границ объекта") as error:
        inspect_pdf_bytes(data, _ON)
    assert error.value.code == "attachment_invalid_structure"

@pytest.mark.parametrize("width", [20, 20_000])
def test_pdf_dictionary_bounded_memory(width: int) -> None:
    data = _pdf(b"<< " + b"".join(b"/k%d [] " % i for i in range(width)) + b">>")
    if width == 20:
        with _peak_below(64 * 1024):
            assert inspect_pdf_bytes(data, _ON).page_count == 1
    else:
        with _peak_below(1_000_000), _rejected():
            inspect_pdf_bytes(data, _ON)

def test_pdf_xref_zero_step_rejected_before_first_frame() -> None:
    with _rejected():
        next(_frames(iter([b"x"]), 0))

@pytest.mark.parametrize("data,reason", [
    (_pdf(b"<< /custom 1 /custom 2 >>"), "повторный ключ"),
    (_pdf(b"<< /Size 1 /Size 2 >>"), "повторный ключ"),
    (_stream(b"\0", b"/Type /XRef /Size 1 /W [0 0 0]"), "ширина записи xref"),
    (_stream(zlib.compress(b"\0"), b"/Type /XRef /Size 1 /W [0 0 0] /Filter /FlateDecode"), "ширина записи xref"),
])
def test_pdf_rejects_duplicate_keys_and_zero_width_xref(data: bytes, reason: str) -> None:
    with pytest.raises(AttachmentError, match=reason):
        inspect_pdf_bytes(data, _ON)

def test_pdf_uri_requires_clickable_context() -> None:
    assert inspect_pdf_bytes(_pdf(b"<< /A " + _URI + b" >>"), _ON).has_user_hyperlinks
    with _rejected():
        inspect_pdf_bytes(_pdf(b"<< /Unknown " + _URI + b" >>"), _ON)
