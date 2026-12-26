"""W15. Реальные pipe, конкуренция, Seatbelt и HTTP до границы CLI."""
from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path

import pytest

import server
from adapters.stdio_resident_adapter import StdioResidentAdapter
from core import delivery_methods as dm, office_converter as office
from core.attachment_admission import AttachmentAdmission
from core.attachment_contract import AttachmentError, AttachmentSettings, WritePolicy
from core.attachment_pdf import inspect_pdf_bytes
from core.backend_adapter import AdapterRegistry, InlineAttachmentIngress
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.stdio_resident.full_write import StdioWriteCancelled, StdioWriteTimeout, write_all
from core.stdio_resident.process_io import ResidentProcessHandle, StdioWriteError
from core.stdio_resident.protocol_driver import DecodedChunk, StdioProbeIsolationProtocol
from core.stdio_resident.runtime_types import ResidentTurnOptions
from scripts.attachment_capability_probe import _part, _pptx, _sample
from tests.transport_wire_support import RunningHTTPServer

_MAC = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt")
_OFFICE = AttachmentSettings(office_enabled=True)
_MODEL = "claude-sonnet-5-5"
_FRAME = 5 * 1024**2


class _ShortWriter:
    def __init__(self) -> None:
        self.parts: list[memoryview] = []

    def write(self, data: object) -> int:
        assert isinstance(data, memoryview)
        self.parts.append(data[:7])
        return len(self.parts[-1])

def test_cancel_before_first_byte_and_short_writes() -> None:
    sink = _ShortWriter()
    cancel = threading.Event()
    cancel.set()
    data = bytes(range(256)) * 4
    with pytest.raises(StdioWriteCancelled) as error:
        write_all(sink, data, WritePolicy(), cancel, allow_no_fd=True)
    assert error.value.partial_written is False and not sink.parts
    cancel.clear()
    assert write_all(sink, data, WritePolicy(), cancel, allow_no_fd=True) == 1024
    assert len(sink.parts) == 147 and b"".join(sink.parts) == data


@pytest.fixture
def resident(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ResidentProcessHandle]:
    monkeypatch.setenv("BRIDGE_CLAUDE_P_STDIN_FULL_WRITE_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_CLAUDE_P_STDIN_WRITE_TIMEOUT_S", "10")
    handle = ResidentProcessHandle.spawn(["/bin/cat"], str(tmp_path), env={},
                                          frame_max_bytes=_FRAME, stdout_queue_bytes=_FRAME)
    try:
        yield handle
    finally:
        handle.terminate_gracefully(grace_s=0.2)


def test_pipe_roundtrip_and_blocking_mode(resident: ResidentProcessHandle) -> None:
    payload = b"abcde" * 1024**2
    assert resident.proc.stdin is not None
    fd = resident.proc.stdin.fileno()
    assert os.get_blocking(fd)
    resident.write(payload + b"\n")
    assert os.get_blocking(fd)
    line = resident.read_stdout_line(5)
    assert line is not None and line.line.encode() == payload
    assert not resident._poisoned


def test_cancel_after_pipe_progress(resident: ResidentProcessHandle, monkeypatch: pytest.MonkeyPatch) -> None:
    cancel = threading.Event()
    assert resident.proc.stdin is not None
    fd, write = resident.proc.stdin.fileno(), os.write

    def interrupt(target: int, data: memoryview) -> int:
        count = write(target, data)
        if target == fd and count:
            cancel.set()
        return count

    monkeypatch.setattr(os, "write", interrupt)
    with pytest.raises(StdioWriteError) as error:
        resident.write(b"first\nsecond\n", policy=WritePolicy(chunk_bytes=6), cancel_event=cancel)
    assert isinstance(error.value.__cause__, StdioWriteCancelled)
    assert error.value.__cause__.partial_written and error.value.partial_written
    assert resident._poisoned and error.value.poisoned and os.get_blocking(fd)
    line = resident.read_stdout_line(5)
    assert line is not None and line.line == "first"


def test_env_timeout_and_legacy_switch(resident: ResidentProcessHandle, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_CLAUDE_P_STDIN_WRITE_TIMEOUT_S", "0")
    with pytest.raises(StdioWriteError) as error:
        resident.write(b"expired\n")
    assert isinstance(error.value.__cause__, StdioWriteTimeout)
    assert error.value.__cause__.http_status == 504 and not resident._poisoned
    monkeypatch.setenv("BRIDGE_CLAUDE_P_STDIN_FULL_WRITE_ENABLED", "0")
    monkeypatch.setenv("BRIDGE_CLAUDE_P_STDIN_WRITE_TIMEOUT_S", "10")
    resident.write(b"legacy\n")
    line = resident.read_stdout_line(5)
    assert line is not None and line.line == "legacy"

@pytest.fixture
def admission() -> AttachmentAdmission:
    return AttachmentAdmission(AttachmentSettings(heavy_admission_enabled=True), clock=lambda: 0.0)


@pytest.mark.parametrize("kind,limit", [("heavy", 2), ("office", 1), ("slot", 4)])
def test_capacity_without_queue(admission: AttachmentAdmission, kind: str, limit: int) -> None:
    with ExitStack() as stack:
        for _ in range(limit):
            stack.enter_context(admission.acquire_lease(0, **{kind: True}))
        with pytest.raises(AttachmentError) as error:
            admission.acquire_lease(0, **{kind: True})
        assert (error.value.code, error.value.http_status) == ("attachment_capacity_exhausted", 429)
        assert f"kind={kind} limit={limit} " in error.value.detail
    assert admission.snapshot()[f"{kind}_inflight"] == 0


def test_office_rejection_returns_heavy_slot(admission: AttachmentAdmission) -> None:
    with admission.acquire_lease(0, office=True):
        with pytest.raises(AttachmentError) as error:
            admission.acquire_lease(0, heavy=True, office=True)
        assert error.value.http_status == 429 and "kind=office " in error.value.detail
        assert admission.snapshot()["heavy_inflight"] == 0
        with admission.acquire_lease(0, heavy=True), admission.acquire_lease(0, heavy=True):
            assert admission.snapshot()["heavy_inflight"] == 2


def test_rss_recalibration(admission: AttachmentAdmission) -> None:
    assert not admission.record_rss_sample(110, 100)
    assert admission.record_rss_sample(111, 100)
    assert admission.snapshot()["effective_heavy_cap"] == 1
    with admission.acquire_lease(0, heavy=True):
        with pytest.raises(AttachmentError) as error:
            admission.acquire_lease(0, heavy=True)
        assert "kind=heavy limit=1 " in error.value.detail


def test_release_race_returns_exactly_one_slot(admission: AttachmentAdmission) -> None:
    barrier = threading.Barrier(8, timeout=5)
    with admission.acquire_lease(0, slot=True), admission.acquire_lease(0, slot=True) as lease:
        def release(_: int) -> None:
            barrier.wait()
            lease.release()

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(release, range(8), timeout=6))
        assert lease.released and admission.snapshot()["slot_inflight"] == 1
    assert admission.snapshot()["slot_inflight"] == 0


@pytest.mark.parametrize("mime,enabled,status", [
    (dm.PPTX_MIME, False, 503),
    ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", True, 415),
])
def test_office_gates(mime: str, enabled: bool, status: int) -> None:
    with pytest.raises(AttachmentError) as error:
        office.convert_office(_pptx(), mime, AttachmentSettings(office_enabled=enabled))
    assert error.value.http_status == status


def test_startup_gc_only_stale_real_jobs(tmp_path: Path) -> None:
    original = set(tmp_path.iterdir())
    for name in ("cab-office-old", "cab-office-new", "other"):
        (tmp_path / name).mkdir()
        os.utime(tmp_path / name, (950, 950) if name.endswith("new") else (100, 100))
    (tmp_path / "cab-office-link").symlink_to(tmp_path / "other")
    assert office.startup_gc(tmp_path, 100, now=1000) == 1
    assert {p.name for p in set(tmp_path.iterdir()) - original} == {"other", "cab-office-new", "cab-office-link"}


def test_seatbelt_profile_denies_users_except_job() -> None:
    job = Path("/Users/test/cab-office-one")
    profile = office.build_sandbox_profile(job)
    assert "(deny network-outbound)" in profile
    for op in ("file-read*", "file-write*"):
        assert profile.index(f'(deny {op} (subpath "/Users"))') < profile.index(f'(allow {op} (subpath "{job}"))')


@_MAC
def test_sandbox_self_test(tmp_path: Path) -> None:
    assert office.verify_sandbox_self_test(_OFFICE, tmp_path.resolve())


@_MAC
@pytest.mark.parametrize("cancelled", [True, False])
def test_office_interrupt_reaps_child_and_cleans_job(cancelled: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    cancel = threading.Event()
    children: list[tuple[subprocess.Popen[bytes], Path]] = []
    popen = subprocess.Popen

    def launch(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        if "--convert-to" not in argv:
            return popen(argv, **kwargs)
        # Сохраняем sandbox-exec, сессию и каналы. Для воспроизводимого зависания запускаем sleep.
        child = popen([*argv[:3], "/bin/sleep", "30"], **kwargs)
        children.append((child, Path(str(kwargs["cwd"]))))
        if cancelled:
            cancel.set()
        return child

    monkeypatch.setattr(subprocess, "Popen", launch)
    settings = replace(_OFFICE, office_timeout_s=2, stdin_poll_slice_s=0.02)
    try:
        with pytest.raises(AttachmentError) as error:
            office.convert_office(_pptx(), dm.PPTX_MIME, settings, cancel)
        expected = ("client_disconnected", 499, "") if cancelled else ("office_conversion_failed", 422, "timeout")
        assert (error.value.code, error.value.http_status, error.value.detail) == expected
        [(child, job)] = children
        assert child.returncode in (-signal.SIGTERM, -signal.SIGKILL)
        assert job.name.startswith("cab-office-") and not job.exists()
    finally:
        for child, _ in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=2)

@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[int, list[bytes]]]:
    wires: list[bytes] = []
    def capture(envelope: ResidentTurnEnvelope, options: ResidentTurnOptions) -> Iterator[DecodedChunk]:
        context = dict(options.extra_turn_context or {})
        assert context.get("attachment_set") is dm.get_active_attachment_set()
        if dm.get_active_attachment_set():
            assert envelope.identity.ephemeral and not context["conversation_key"]
        driver = adapter._driver
        assert isinstance(driver, StdioProbeIsolationProtocol)
        context["cli_argv"] = driver.build_zero_canon_argv(driver.build_argv(["claude"], {"model": _MODEL, "review_profile": "Zero-Canon"}))
        wires.append(driver.encode_turn(envelope.full_prompt, context))
        yield DecodedChunk(text="received", is_terminal=True)
    for flag in ("TELEMETRY", "RESILIENCE", "DETACHED_TURNS", "NONSTREAM_VIA_STREAM", "TRANSPORT_ROUTING"):
        monkeypatch.setenv(f"BRIDGE_{flag}_ENABLED", "0")
    for flag in ("STDIO_RESIDENT", "STDIO_SUPPRESS_BUILTIN_TOOLS", "ATTACHMENTS"):
        monkeypatch.setenv(f"BRIDGE_{flag}_ENABLED", "1")
    monkeypatch.setattr(server, "_log", lambda _: None)
    monkeypatch.setattr(server, "AUTH_KEY", "local-test")
    monkeypatch.setattr(server, "TOKEN_CACHE", server.TokenCache(path=tmp_path / "absent", environ={"BRIDGE_KEY": "local-test"}))
    for flag in ("INLINE_ATTACHMENTS", "DOCUMENTS", "OFFICE"):
        monkeypatch.setenv(f"BRIDGE_CLAUDE_P_{flag}_ENABLED", "1")
    for field, value in vars(InlineAttachmentIngress()).items():
        monkeypatch.setattr(server._inline_attachments, field, value)
    adapter = StdioResidentAdapter("claude-p", {"options": {"protocol": "claude-stream-json"}}, lambda: server.FLEET)
    registry = AdapterRegistry()
    registry.register(adapter)
    monkeypatch.setattr(server, "BACKENDS", registry)
    monkeypatch.setattr(adapter._runtime, "execute_turn", capture)
    try:
        with RunningHTTPServer(server.Handler) as httpd:
            yield httpd.port, wires
    finally:
        adapter.shutdown(2)

def _post(port: int, fmt: str = "") -> tuple[int, str | None]:
    parts: list[dict[str, object]] = [{"type": "text", "text": "test input"}]
    if fmt:
        parts.append(_part(*_sample(fmt)))
    body = json.dumps({"model": _MODEL, "messages": [{"role": "user", "content": parts}]})
    with closing(HTTPConnection("127.0.0.1", port, timeout=30)) as conn:
        conn.request("POST", "/v1/chat/completions", body, {"Authorization": "Bearer local-test", "Content-Type": "application/json", "X-Review-Profile": "Zero-Canon"})
        response = conn.getresponse()
        return response.status, json.loads(response.read()).get("error", {}).get("code")

@pytest.mark.parametrize("fmt", ["png", "pdf", pytest.param("pptx", marks=_MAC)])
def test_http_ingress_to_wire(gateway: tuple[int, list[bytes]], monkeypatch: pytest.MonkeyPatch, fmt: str) -> None:
    port, wires = gateway
    assert _post(port, fmt) == (200, None)
    text, block = json.loads(wires[0])["message"]["content"]
    mime, data = _sample(fmt)
    assert "[attachment]" in text["text"] and base64.b64encode(data).decode() not in text["text"]
    assert block["type"] == ("image" if fmt == "png" else "document")
    source = block["source"]
    decoded = base64.b64decode(source["data"], validate=True)
    if fmt == "pptx":
        assert source["media_type"] == "application/pdf" and inspect_pdf_bytes(decoded, _OFFICE).page_count == 1
    else:
        assert (source["media_type"], decoded) == (mime, data)
    with monkeypatch.context() as disabled:
        disabled.setenv("BRIDGE_CLAUDE_P_INLINE_ATTACHMENTS_ENABLED", "0")
        assert _post(port, fmt) == (503, "inline_attachments_disabled") and len(wires) == 1
    monkeypatch.setenv("BRIDGE_ATTACHMENTS_ENABLED", "0")
    assert _post(port, fmt) == (503, "inline_attachments_disabled") and len(wires) == 1
    assert _post(port) == (200, None) and "test input" in json.loads(wires[1])["message"]["content"]
