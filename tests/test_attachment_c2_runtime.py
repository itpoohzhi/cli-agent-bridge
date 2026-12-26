"""Cycle 2 — Office isolation, admission, resident wire and offline probe checks."""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import replace
from http.client import HTTPMessage
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import pytest

from core import delivery_methods as dm, exec_profile_resident, office_converter as office, office_sandbox as sandbox
from core.attachment_admission import AttachmentAdmission
from core.attachment_contract import AttachmentBlock, AttachmentError, AttachmentSet, AttachmentSettings, WritePolicy
from core.attachment_history import canonicalize_history
from core.backend_adapter import InlineAttachmentIngress
from core.http_post_context import PostRequestContext
from core.http_post_ingress import read_post_request
from core.multimodal_input_policy import attachment_capability_fields, estimate_attachment_set_tokens
from core.stdio_resident import full_write, process_io, runtime_wire
from core.stdio_resident.claude_attachment_wire import encode_attachment_turn
from scripts import attachment_capability_probe as probe, attachment_probe_support as support

_ON = AttachmentSettings(office_enabled=True, heavy_admission_enabled=True, history_window_turns=3)
_DOC = AttachmentBlock("document", "text/plain", b"x", "digest", 1, source_turn=1)
_FILES = AttachmentSet(blocks=(_DOC,), documents_present=1)
_METHOD = "claude-inline-image"
_SAFE = ("claude", "--setting-sources", "user", "--strict-mcp-config", "--no-session-persistence", "--tools", "")


def test_output_symlink_refused_before_opening_pdf(tmp_path: Path) -> None:
    job, secret = tmp_path / "job", tmp_path / "secret"
    job.mkdir()
    secret.mkdir()
    (secret / "in.pdf").write_bytes(support._pdf())
    identities = office._prepare_job(job, support._pptx())
    (job / "out").rmdir()
    (job / "out").symlink_to(secret)
    with patch.object(os, "open", wraps=os.open) as opened, pytest.raises(OSError):
        office._read_output(job, _ON.max_document_bytes, identities)
    assert [item.args[0] for item in opened.call_args_list] == [job, "out"]
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    assert opened.call_args.args[1] & flags == flags and opened.call_args.kwargs["dir_fd"] is not None


_TREE = """
import os, signal
signal.alarm(10)
if not os.fork():
    os.setsid()
    signal.alarm(10)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(1, str(os.getpid()).encode() + b'\\n')
signal.pause()
"""


@pytest.fixture
def detached_tree() -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    proc = subprocess.Popen([sys.executable, "-IS", "-c", _TREE], start_new_session=True, stdout=subprocess.PIPE)
    child = None
    try:
        assert proc.stdout and select.select([proc.stdout], [], [], 3)[0]
        child = int(proc.stdout.readline())
        assert os.getsid(child) == child
        yield proc, child
    finally:
        if child is not None:
            with suppress(ProcessLookupError):
                if os.getsid(child) == child:
                    os.kill(child, signal.SIGKILL)
        proc.kill()
        proc.wait()
        if proc.stdout:
            proc.stdout.close()


@pytest.mark.parametrize("cancelled", [True, False])
def test_self_test_reaps_detached_descendant(
    tmp_path: Path, cancelled: bool, detached_tree: tuple[subprocess.Popen[bytes], int],
) -> None:
    proc, child = detached_tree
    event = Event()
    settings = replace(_ON, stdin_kill_grace_s=0.5, stdin_poll_slice_s=0.25)
    deadline = time.monotonic() + settings.office_timeout_s
    clock = SimpleNamespace(monotonic=time.monotonic, sleep=time.sleep)

    def launch(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        if cancelled:
            event.set()
        else:
            # Expire the conversion deadline, keeping real time for OS reaping.
            clock.monotonic = lambda: time.monotonic() + settings.office_timeout_s
        return proc

    runner = SimpleNamespace(**vars(subprocess))
    runner.Popen = launch
    with patch.object(sandbox, "subprocess", runner), patch.object(sandbox, "time", clock):
        with pytest.raises(AttachmentError) as error:
            sandbox.verify_sandbox_self_test(settings, tmp_path, deadline=deadline, cancel_event=event)
    expected = (499, "client_disconnected", "") if cancelled else (422, "office_conversion_failed", "timeout")
    assert (error.value.http_status, error.value.code, error.value.detail) == expected
    assert proc.returncode in (-signal.SIGTERM, -signal.SIGKILL)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)

def test_single_monotonic_deadline_through_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    event = Event()
    clock = Mock()
    clock.monotonic.return_value = 10
    check = Mock(side_effect=lambda *a, **kw: setattr(clock.monotonic, "return_value", 12))
    run = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(office, "time", clock)
    monkeypatch.setattr(office, "_boot_id", lambda *_: "boot")
    monkeypatch.setattr(office, "verify_sandbox_self_test", check)
    monkeypatch.setattr(office, "_run_soffice", run)
    with patch.object(sandbox, "time", clock), pytest.raises(AttachmentError):
        office.convert_office(support._pptx(), dm.PPTX_MIME, _ON, event)
    deadline = 10 + _ON.office_timeout_s
    check.assert_called_once_with(_ON, ANY, deadline=deadline, cancel_event=event)
    run.assert_called_once_with(_ON, check.call_args.args[1], deadline=deadline, cancel=event)
    assert not check.call_args.args[1].exists()


def test_gc_previous_boot_even_when_fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_CLAUDE_P_OFFICE_BOOT_MARKER", ".boot")
    for boot in ("old", "new"):
        job = tmp_path / f"cab-office-{boot}"
        job.mkdir()
        (job / ".boot").write_text(boot)
    assert office.startup_gc(tmp_path, _ON.office_gc_max_age_s, boot_id="new") == 1
    assert list(tmp_path.glob("cab-office-*")) == [tmp_path / "cab-office-new"]


@pytest.mark.parametrize("enabled,turn", [(False, 2), (True, 50)])
def test_omission_on_text_turn_and_marker_cost(enabled: bool, turn: int) -> None:
    settings = replace(_ON, history_window_enabled=enabled)
    if enabled:
        assert canonicalize_history([_DOC], [], settings, current_turn=2).active_set.blocks == (_DOC,)
    plan = canonicalize_history([_DOC], [], settings, current_turn=turn)
    files = plan.active_set
    assert plan.reason != "text_only" and not files.blocks and dm.has_attachments(files)
    (marker,) = files.markers
    assert marker.source_turn == 1 and "omitted" in marker.text
    wire = encode_attachment_turn("Q", files, {"suppress_builtin_tools": True, "cli_argv": _SAFE})
    assert json.loads(wire)["message"]["content"][-1]["text"] == marker.text
    assert estimate_attachment_set_tokens(replace(files, markers=(replace(marker, text="x"),)), settings) == 1


def test_current_duplicate_visible_without_history_window() -> None:
    plan = canonicalize_history([], [_DOC, replace(_DOC, source_index=1)], _ON)
    assert plan.active_set.blocks == (_DOC,) and plan.deduped_count == 1
    (marker,) = plan.markers
    assert marker.source_index == 1 and "deduplicated" in marker.text


def test_atomic_composite_lease_and_zero_capacity() -> None:
    gate = AttachmentAdmission(_ON, clock=lambda: 0.0)
    with gate.acquire_lease(0, office=True):
        before = gate.snapshot()
        with pytest.raises(AttachmentError) as error:
            gate.acquire_lease(0, heavy=True, office=True)
        assert error.value.http_status == 429 and "kind=office " in error.value.detail
        assert gate.snapshot()["bucket_tokens"] == before["bucket_tokens"]
        assert gate.snapshot()["heavy_inflight"] == 0
    with pytest.raises(AttachmentError) as error:
        AttachmentAdmission(replace(_ON, heavy_max_inflight=0)).acquire_lease(0, heavy=True)
    assert error.value.http_status == 429 and "kind=heavy limit=0 " in error.value.detail


def test_no_fd_requires_opt_in_and_receives_views() -> None:
    sink = Mock(spec=["write"])
    sink.write.side_effect = len
    policy = WritePolicy(chunk_bytes=2)
    with pytest.raises(full_write.StdioFullWriteError):
        full_write.write_all(sink, b"abc", policy)
    sink.write.assert_not_called()
    assert full_write.write_all(sink, b"abc", policy, allow_no_fd=True) == 3
    chunks = [item.args[0] for item in sink.write.call_args_list]
    assert all(isinstance(chunk, memoryview) for chunk in chunks) and chunks == [b"ab", b"c"]

def test_legacy_frame_limit_and_poisoned_turn_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_CLAUDE_P_STDIN_FULL_WRITE_ENABLED", "1")
    proc = Mock(pid=42)
    with patch.object(process_io, "get_process_start_time", return_value="start"):
        handle = process_io.ResidentProcessHandle(proc, stdin_max_bytes=2)
    with pytest.raises(full_write.StdioWriteError, match="limit"):
        handle.write(b"abc", policy=WritePolicy(enabled=False))
    proc.stdin.write.assert_not_called()
    driver = SimpleNamespace(encode_turn=lambda *_: b"x")
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb", buffering=0) as proc.stdin, \
         patch.object(handle, "terminate_gracefully", side_effect=OSError) as stop, \
         patch.object(full_write, "terminate_process_group") as kill, pytest.raises(full_write.StdioWriteError) as exc:
        runtime_wire._send_turn_input(driver, handle, "Q", {}, 1)
    assert exc.value.poisoned and isinstance(exc.value.__cause__, BrokenPipeError)
    stop.assert_called_once()
    kill.assert_called_once_with(proc, 42, "start", cancel_grace_s=0.0, already_dead=False)
    proc.wait.assert_called_once()

@pytest.mark.parametrize("context", [
    {}, *[{"suppress_builtin_tools": value, **ctx} for ctx in ({}, {"cli_argv": _SAFE}) for value in (None, False, "true")],
    {"suppress_builtin_tools": True, "cli_argv": [*_SAFE, "--add-dir", "/tmp"]},
    {"suppress_builtin_tools": True, "cli_argv": [*_SAFE[:-1], "Read"]},
])
def test_wire_rejects_untrusted_execution(context: dict[str, object]) -> None:
    assert encode_attachment_turn("Q", _FILES, {"suppress_builtin_tools": True, "cli_argv": _SAFE})
    with pytest.raises(AttachmentError) as error:
        encode_attachment_turn("Q", _FILES, context)
    assert (error.value.http_status, error.value.code) == (403, "zero_canon_required")


def test_resident_ignores_client_suppression() -> None:
    data = {"turn_context": {"suppress_builtin_tools": True}, "attachment_set": _FILES}
    identity = SimpleNamespace(ephemeral=True, principal_hash="p")
    envelope = SimpleNamespace(identity=identity, slot_profile="default", review_profile="")
    adapter = SimpleNamespace(_protocol="claude-stream-json")
    with patch.object(exec_profile_resident, "attach_claude_content_blocks", return_value={}) as attach:
        context = exec_profile_resident._resident_context(adapter, data, envelope, "Q")
    assert "suppress_builtin_tools" not in attach.call_args.args[-1]
    assert context["suppress_builtin_tools"] is False


def test_route_kinds_document_probe_and_capability() -> None:
    image = AttachmentBlock("image", "image/png", b"x", "img", 1)
    assert dm.attachment_route_kind(None, False) is None
    assert dm.attachment_route_kind(AttachmentSet(blocks=(image,)), False) == "image"
    assert dm.attachment_route_kind(_FILES, False) == "document"
    assert dm.attachment_route_kind(AttachmentSet(blocks=(image, _DOC)), False) == "mixed"
    assert dm.attachment_route_kind(_FILES, True) == "mixed"
    model = {"images": {"method": _METHOD, "status": "probe"}}
    fleet = {"document_limits": {"types": ["application/pdf", "text/plain", dm.PPTX_MIME]}}
    assert dm.probe_formats(model, fleet, kind="document") == {"application/pdf", "text/plain"}
    settings = replace(_ON, max_pdf_pages=3, pdf_base_tokens=11, pdf_tokens_per_page=7)
    assert attachment_capability_fields(settings).document_tokens == 32
    assert attachment_capability_fields(replace(settings, max_pdf_pages=0)).document_tokens is None


def test_heavy_capacity_rejected_before_body_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_CLAUDE_P_HEAVY_ADMISSION_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_CLAUDE_P_HEAVY_MAX_INFLIGHT", "1")
    limits = {"max_body_bytes": 100, "heavy_body_threshold_bytes": 10}
    ingress = InlineAttachmentIngress()
    host = Mock(FLEET={"image_limits": limits}, _inline_attachments=ingress)
    handler = Mock(path="/v1/chat/completions", headers=HTTPMessage())
    handler.headers["Content-Length"] = "11"
    lease = ingress.acquire_pre_body_lease(11, os.environ, limits)
    assert lease is not None
    with lease:
        assert not read_post_request(PostRequestContext(handler, host))
    handler._reject.assert_called_once_with(429, "attachment_capacity_exhausted", ANY)
    handler.rfile.read.assert_not_called()


def test_disabled_inline_and_pdf_without_office_capacity() -> None:
    messages = [{"role": "user", "content": [support._part(*support._sample("pdf"))]}]
    model = {"images": {"method": _METHOD}}
    ingress = InlineAttachmentIngress()
    limits = dict(enabled=True, documents_enabled=True, heavy_admission_enabled=True, office_max_inflight=0)
    with dm.attachment_set_scope():
        with pytest.raises(AttachmentError) as error:
            ingress._validate(messages, model, "", ({"image_limits": limits}, {}, {}))
        assert (error.value.http_status, error.value.code) == (503, "inline_attachments_disabled")
        limits["inline_enabled"] = True
        assert ingress._validate(messages, model, "", ({"image_limits": limits}, {}, {})) == []
        assert dm.has_attachments(dm.get_active_attachment_set())


def test_probe_flags_and_no_print_calls() -> None:
    assert probe._parse(["--rollback-drill"]).case == "rollback"
    assert probe._parse(["--case", "soffice-timeout", "--expect-cleanup"]).expect_cleanup
    for module in (probe, support):
        assert "print(" not in Path(module.__file__).read_text()

def test_probe_auth_scope_and_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_KEY", "dummy-probe-key")
    monkeypatch.setenv("HUB_BRIDGE_URL", "http://127.0.0.1:8001/v1")
    request = probe._parse(["--case", "png", "--live"])
    part = support.ProbePart(*support._sample("png"))
    other = replace(request, hub_url="http://127.0.0.1:8002/v1")
    assert probe._http_request(request, part).get_header("Authorization") == "Bearer dummy-probe-key"
    assert not probe._http_request(other, part).has_header("Authorization")
    doc = {"backend": "claude-p", "model": request.model, "binary_sha256": "a" * 64, "choices": [{"message": {"content": "red"}}]}
    for change in ({}, {"binary_sha256": "b" * 64}, {"model": "other"}):
        raw = json.dumps(doc | change).encode()
        response = probe._decode_response(request, "a" * 64, 200, {"x-request-id": "probe-1"}, raw)
        assert response.passed is (not change)
    del doc["backend"]
    assert probe._decode_response(request, "a" * 64, 200, {"x-request-id": "probe-1"}, json.dumps(doc).encode()).passed is False
