"""Fixtures, immutable probe contracts and isolated local checks for P6/P7."""
from __future__ import annotations

import base64
import io
import json
import os
import select
import signal
import stat
import subprocess
import tempfile
import threading
import time
import zipfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch

from adapters.stdio_resident_adapter import StdioResidentAdapter
from adapters.stdio_resident_runtime import ResidentTrustConfig
from core import backend_adapter, exec_profile_resident, office_converter
from core.attachment_contract import PDF_MIME, PPTX_MIME, AttachmentBlock, AttachmentError, AttachmentSet, AttachmentSettings, settings_from_mapping
from core.claude_session import SessionConfig, SessionStore, assert_zero_canon_argv_safe, plan_session
from core.delivery_methods import attachment_set_scope, get_active_attachment_set
from core.stdio_resident.claude_attachment_wire import encode_attachment_turn
from core.stdio_resident import runtime_wire
from core.stdio_resident.zero_canon_router import zero_canon_isolation

# Однопиксельные красные кадры. Ожидаемый цвет не передаётся в подсказке.
_PIXELS = MappingProxyType({
    "png": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC",
    "jpeg": ("/9j//gAQTGF2YzYyLjI4LjEwMQD/2wBDAAgEBAQEBAUFBQUFBQYGBgYGBgYGBgYGBgYHBwcICAgHBwcGBgcH"
             "CAgICAkJCQgICAgJCQoKCgwMCwsODg4RERT/xABNAAEBAAAAAAAAAAAAAAAAAAAABgEBAQEAAAAAAAAAAAAAAAAA"
             "AAYHEAEAAAAAAAAAAAAAAAAAAAAAEQEAAAAAAAAAAAAAAAAAAAAA/8AAEQgAAQABAwESAAISAAMSAP/aAAwDAQACEQMRAD8AixJjfx//2Q=="),
    "gif": "R0lGODlhAQABAIAAAP8AAAAAACwAAAAAAQABAAACAkQBADs=",
    "webp": "UklGRhYAAABXRUJQVlA4TAoAAAAvAAAAAIj+R/8D",
})
_LOCAL = ("raw-pptx", "zero-canon", "soffice-timeout", "rollback")
_XML = "http://schemas.openxmlformats.org"
_REL = f"{_XML}/officeDocument/2006/relationships"

def _pdf() -> bytes:
    text = "BT /F1 32 Tf 50 120 Td (CAB71) Tj ET"
    objects = (
        "<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 250] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(text)} >>\nstream\n{text}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    )
    doc = "%PDF-1.4\n"
    xref = "xref\n0 6\n0000000000 65535 f \n"
    for index, obj in enumerate(objects, 1):
        xref += f"{len(doc):010} 00000 n \n"
        doc += f"{index} 0 obj\n{obj}\nendobj\n"
    return f"{doc}{xref}trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{len(doc)}\n%%EOF\n".encode()

def _rels(kind: str, target: str) -> str:
    return (f'<Relationships xmlns="{_XML}/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{_REL}/{kind}" Target="{target}"/></Relationships>')

def _pptx() -> bytes:
    ns = f'xmlns:p="{_XML}/presentationml/2006/main" xmlns:r="{_REL}" xmlns:a="{_XML}/drawingml/2006/main"'
    mime = "application/vnd.openxmlformats-officedocument.presentationml"
    parts = {
        "[Content_Types].xml": (
            f'<Types xmlns="{_XML}/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Override PartName="/ppt/presentation.xml" ContentType="{mime}.presentation.main+xml"/>'
            f'<Override PartName="/ppt/slides/slide1.xml" ContentType="{mime}.slide+xml"/></Types>'),
        "_rels/.rels": _rels("officeDocument", "ppt/presentation.xml"),
        "ppt/presentation.xml": (
            f'<p:presentation {ns}><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>'
            '<p:sldSz cx="9144000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>'),
        "ppt/_rels/presentation.xml.rels": _rels("slide", "slides/slide1.xml"),
        "ppt/slides/slide1.xml": (
            f'<p:sld {ns}><p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/>'
            '<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/><p:sp><p:nvSpPr>'
            '<p:cNvPr id="2" name="Code"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
            '<p:spPr><a:xfrm><a:off x="1000000" y="1000000"/><a:ext cx="6000000" cy="3000000"/>'
            '</a:xfrm></p:spPr><p:txBody><a:bodyPr/><a:p><a:r><a:rPr sz="3200"/><a:t>CAB71</a:t>'
            '</a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>'),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for path, body in parts.items():
            archive.writestr(zipfile.ZipInfo(path), body)
    return buf.getvalue()

def _sample(case: str) -> tuple[str, bytes]:
    if case in ("pptx", "raw-pptx", "soffice-timeout", "rollback"):
        return PPTX_MIME, _pptx()
    if case == "pdf":
        return PDF_MIME, _pdf()
    fmt = case if case in _PIXELS else "png"
    return f"image/{fmt}", base64.b64decode(_PIXELS[fmt], validate=True)

def _part(mime: str, data: bytes) -> dict[str, object]:
    url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    if mime.startswith("image/"):
        return {"type": "image_url", "image_url": {"url": url}}
    ext = "pptx" if mime == PPTX_MIME else "pdf"
    return {"type": "file", "file": {"filename": f"probe.{ext}", "file_data": url}}

@dataclass(frozen=True, slots=True)
class ProbePart:
    mime: str
    data: bytes

    def wire(self) -> dict[str, object]:
        return _part(self.mime, self.data)

@dataclass(frozen=True, slots=True)
class ProbeRequest:
    case: str
    model: str
    effort: str | None
    hub_url: str
    live: bool
    expect_reject: bool
    expect_cleanup: bool

@dataclass(frozen=True, slots=True)
class ProbeResponse:
    status: int
    passed: bool
    code: str = ""
    request_id: str | None = None
    canary_hits: int | None = None

@dataclass(frozen=True, slots=True)
class ProbeReceipt:
    case: str
    model: str
    status: int
    verdict: str
    sha256: str
    binary_sha256: str | None
    verified_at: str
    live: bool
    effort: str | None
    request_id: str | None
    code: str | None
    SESSION_PERSISTENCE_CANARY_HITS: int | None
    schema: str = "attachment-probe-receipt/1"

    def to_dict(self) -> dict[str, object]:
        return {k: v for k, v in asdict(self).items() if v is not None or k == "binary_sha256"}

def _object(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value

def _rollback(part: Mapping[str, object]) -> ProbeResponse:
    base = replace(settings_from_mapping({}, os.environ), inline_enabled=True, documents_enabled=True, office_enabled=True)
    model = {"images": {"method": "claude-inline-image"}}
    converted = AttachmentBlock("document", PDF_MIME, pdf := _pdf(), "probe", len(pdf), page_count=1)
    for enabled in (False, True):
        settings = replace(base, enabled=enabled)
        content: list[Mapping[str, object]] = [{"type": "text", "text": "OK"}]
        collect = partial(backend_adapter.InlineAttachmentIngress()._validate, [{"role": "user", "content": content}],
                          model, "", ({"image_limits": asdict(settings)}, {}, {}))
        with attachment_set_scope(), patch.object(backend_adapter, "convert_office", return_value=converted) as convert:
            if collect() != [] or get_active_attachment_set() is not None:
                return ProbeResponse(200, False)
            wire = encode_attachment_turn("OK", AttachmentSet(), settings=settings)
            if wire != b'{"type": "user", "message": {"role": "user", "content": "OK"}}\n':
                return ProbeResponse(200, False)
            content.append(part)
            try:
                collect()
            except AttachmentError as error:
                if any((enabled, convert.called, get_active_attachment_set(), error.http_status != 503,
                        error.code != "inline_attachments_disabled")):
                    return ProbeResponse(error.http_status, False, error.code)
            else:
                if not all((enabled, convert.call_count == 1, get_active_attachment_set())):
                    return ProbeResponse(200, False)
    return ProbeResponse(503, True, "inline_attachments_disabled")

def _zero_canon(files: AttachmentSet, request: ProbeRequest) -> ProbeResponse:
    adapter = StdioResidentAdapter("claude-p", {"protocol": "claude-stream-json"}, cli_argv=["claude"])
    driver = adapter._driver
    data = dict(review_profile="Zero-Canon", prompt="OK", model=request.model, effort=request.effort, attachment_set=files)
    store = SessionStore(SessionConfig(enabled=True))
    with patch.object(SessionStore, "lease", autospec=True, side_effect=SessionStore.lease) as sink:
        turn = exec_profile_resident.prepare_resident_chat(adapter, data, ResidentTrustConfig())
        env, context = turn.envelope, turn.extra_turn_context
        headers = {"X-Review-Profile": env.review_profile, "X-Session-Id": "persistence-canary"}
        with plan_session(store, data, headers) as (plan, lease), zero_canon_isolation(driver, env.review_profile) as iso:
            argv = iso.argv(turn.options.argv_builder(), env.model, env.effort)
            assert_zero_canon_argv_safe(argv, zero_canon=True)
            if (not {("--tools", ""), ("--setting-sources", "user")} <= set(zip(argv, argv[1:]))
                    or not {"--no-session-persistence", "--strict-mcp-config"} <= set(argv)
                    or any(a.partition("=")[0] == "--add-dir" for a in argv)):
                return ProbeResponse(0, False)
            stream = io.BytesIO()
            handle = SimpleNamespace(generation=1, cli_argv=tuple(argv), write=stream.write)
            context["session_id"] = plan.session_id
            runtime_wire._send_turn_input(driver, handle, env.full_prompt, context, adapter._config.handshake_timeout_s)
            wire = _object(json.loads(stream.getvalue()))
    hits = sink.call_count
    if any((lease, store.snapshot(), "session_id" in wire, context.get("cli_argv") != tuple(argv),
            not isinstance(_object(wire["message"])["content"], list))):
        return ProbeResponse(0, False, canary_hits=hits)
    try:
        driver.encode_turn("OK", dict(context, suppress_builtin_tools=False))
    except AttachmentError as error:
        valid = (error.code, error.http_status, hits) == ("zero_canon_required", 403, 0)
        return ProbeResponse(error.http_status, valid, error.code, canary_hits=hits)
    return ProbeResponse(200, False, canary_hits=hits)

_TREE = """import os, signal
if not os.fork():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(1, str(os.getpid()).encode() + b'\\n')
signal.pause()
"""

def _check_launch(argv: tuple[str, ...], cwd: Path, env: Mapping[str, str]) -> None:
    if (Path(argv[0]).name, argv[1]) != ("sandbox-exec", "-p") or "--convert-to" not in argv:
        raise ValueError("unexpected converter argv")
    if not all(("(allow process-fork)" not in argv[2], "(deny default)" in argv[2], "(deny network-outbound)" in argv[2])):
        raise ValueError("missing sandbox restrictions")
    if (env.get("HOME"), env.get("TMPDIR")) != (str(cwd), str(cwd)) or env.keys() & {"BRIDGE_KEY", "HUB_API_KEY", "ANTHROPIC_API_KEY"}:
        raise ValueError("unsafe converter environment")
    modes = tuple(stat.S_IMODE(path.lstat().st_mode) for path in (cwd, cwd / "in.pptx"))
    if modes != (0o700, 0o600) or not cwd.name.startswith("cab-office-"):
        raise ValueError("unsafe job")

def _launch(argv: tuple[str, ...], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[subprocess.Popen[bytes], int]:
    _check_launch(argv, cwd, env)
    python = ["/usr/bin/python3", "-I", "-S", "-c"]
    check = "import errno, os\ntry: os.fork()\nexcept OSError as e:\n if e.errno == errno.EPERM: os.write(1, b'denied')"
    probe = subprocess.check_output([*argv[:3], *python, check], cwd=cwd, env=env, timeout=timeout, stderr=subprocess.DEVNULL)
    if probe != b"denied":
        raise RuntimeError("fork not denied")
    proc = subprocess.Popen([*python, _TREE], cwd=cwd, env=env, start_new_session=True,
                            stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if proc.stdout is None or not select.select([proc.stdout], [], [], timeout)[0]:
            raise RuntimeError("missing descendant")
        return proc, int(proc.stdout.readline())
    except BaseException:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise
    finally:
        if proc.stdout is not None:
            proc.stdout.close()

def _stopped(proc: subprocess.Popen[bytes], child: int, settings: AttachmentSettings) -> bool:
    end = time.monotonic() + settings.stdin_kill_grace_s
    while True:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return proc.poll() in (-signal.SIGTERM, -signal.SIGKILL)
        if (remaining := end - time.monotonic()) <= 0:
            return False
        time.sleep(min(remaining, settings.stdin_poll_slice_s))

def _stop_probe(data: bytes, cancel: bool) -> ProbeResponse:
    event = threading.Event()
    base = settings_from_mapping({}, os.environ)
    settings = replace(base, office_enabled=True, office_timeout_s=base.stdin_kill_grace_s,
                       stdin_poll_slice_s=base.stdin_kill_grace_s / 2)  # Reserve half the grace for KILL and reaping.
    children: list[tuple[subprocess.Popen[bytes], int]] = []
    def launch(argv: list[str], *, cwd: Path, env: Mapping[str, str], **kwargs: object) -> subprocess.Popen[bytes]:
        if kwargs.get("start_new_session") is not True:
            raise ValueError("missing process group")
        children.append(_launch(tuple(argv), cwd, env, AttachmentSettings().office_timeout_s))
        if cancel:
            event.set()
        return children[-1][0]
    with tempfile.TemporaryDirectory() as root:
        jobs = SimpleNamespace(mkdtemp=partial(tempfile.mkdtemp, dir=root))
        runner = SimpleNamespace(**dict(vars(subprocess), Popen=launch))
        try:
            with patch.object(office_converter, "subprocess", runner), patch.object(office_converter, "tempfile", jobs):
                office_converter.convert_office(data, PPTX_MIME, settings, event)
        except AttachmentError as error:
            expected = ("client_disconnected", 499, "") if cancel else ("office_conversion_failed", 422, "timeout")
            valid = (error.code, error.http_status, error.detail) == expected and not getattr(error, "__notes__", ())
            stopped = len(children) == 1 and _stopped(*children[0], settings)
            return ProbeResponse(error.http_status, all((valid, stopped, not os.listdir(root))), error.code)
        finally:
            for proc, child in children:
                if not _stopped(proc, child, settings):
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=settings.stdin_kill_grace_s)
    return ProbeResponse(200, False)
