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
import zipfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch

from core import office_converter
from core.attachment_contract import PPTX_MIME, AttachmentError, AttachmentSet, AttachmentSettings, settings_from_mapping
from core.backend_adapter import InlineAttachmentIngress
from core.claude_session import SessionConfig, SessionStore, assert_zero_canon_argv_safe, plan_session
from core.delivery_methods import attachment_set_scope
from core.stdio_resident.claude_attachment_wire import encode_attachment_turn
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.claude_turn_wire import build_claude_turn_options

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
        return "application/pdf", _pdf()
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

def _object(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value

def _rollback(part: Mapping[str, object]) -> ProbeResponse:
    settings = settings_from_mapping({}, os.environ)

    @InlineAttachmentIngress().wrap_collector(lambda: {"image_limits": asdict(settings)}, {}, {})
    def collect(request: Mapping[str, object], model: Mapping[str, object], effort: str) -> list[Mapping[str, str | bytes]]:
        raise RuntimeError("unexpected legacy fallback")

    model = {"images": {"method": "claude-inline-image"}}
    content: list[Mapping[str, object]] = [{"type": "text", "text": "OK"}]
    request = {"messages": [{"role": "user", "content": content}]}
    with attachment_set_scope():
        wire = encode_attachment_turn("OK", AttachmentSet(), settings=settings)
        if collect(request, model, "") or _object(_object(json.loads(wire))["message"])["content"] != "OK":
            return ProbeResponse(200, False)
        content.append(part)
        try:
            collect(request, model, "")
        except AttachmentError as error:
            disabled = not settings.enabled and not (settings.inline_enabled and settings.office_enabled)
            typed = error.code in ("inline_attachments_disabled", "office_converter_disabled")
            return ProbeResponse(error.http_status, disabled and typed and error.http_status == 503, error.code)
    return ProbeResponse(200, False)

def _zero_canon(files: AttachmentSet, request: ProbeRequest) -> ProbeResponse:
    driver = ClaudeStreamJsonDriver()
    envelope = SimpleNamespace(review_profile="Zero-Canon", slot_profile="tools-suppressed",
                               model=request.model, effort=request.effort)
    options = build_claude_turn_options({}, envelope)
    argv = driver.build_zero_canon_argv(driver.build_argv(["claude"], options))
    assert_zero_canon_argv_safe(argv, zero_canon=True)
    if argv[argv.index("--tools") + 1] != "" or any(a.split("=")[0] == "--add-dir" for a in argv):
        return ProbeResponse(0, False)
    store = SessionStore(SessionConfig(enabled=True))
    headers = {"X-Review-Profile": options["review_profile"], "X-Session-Id": "persistence-canary"}
    with plan_session(store, {}, headers) as (plan, lease):
        context = dict(options, cli_argv=argv, attachment_set=files, session_id=plan.session_id)
        wire = driver.encode_turn("OK", context)
        hits = int(lease is not None) + len(store.snapshot()) + int("session_id" in _object(json.loads(wire)))
    try:
        driver.encode_turn("OK", dict(context, suppress_builtin_tools=False))
    except AttachmentError as error:
        valid = (error.code, error.http_status, hits) == ("zero_canon_required", 403, 0)
        return ProbeResponse(error.http_status, valid, error.code, canary_hits=hits)
    return ProbeResponse(200, False, canary_hits=hits)

_TREE = """
import os, signal
if not os.fork():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(1, str(os.getpid()).encode() + b'\\n')
signal.pause()
"""

def _check_launch(argv: tuple[str, ...], cwd: Path) -> None:
    if Path(argv[0]).name != "sandbox-exec" or argv[1] != "-p" or "--convert-to" not in argv:
        raise ValueError("unexpected converter argv")
    if not all(rule in argv[2] for rule in ("(deny default)", "(deny network-outbound)")):
        raise ValueError("missing sandbox restrictions")
    modes = tuple(stat.S_IMODE(path.lstat().st_mode) for path in (cwd, cwd / "in.pptx"))
    if modes != (0o700, 0o600) or not cwd.name.startswith("cab-office-"):
        raise ValueError("unsafe job")

def _launch(argv: tuple[str, ...], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[subprocess.Popen[bytes], int]:
    _check_launch(argv, cwd)
    proc = subprocess.Popen([*argv[:3], "/usr/bin/python3", "-I", "-S", "-c", _TREE],
                            cwd=cwd, env=env, start_new_session=True, stdout=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if proc.stdout is None or not select.select([proc.stdout], [], [], timeout)[0]:
            raise RuntimeError("missing descendant")
        return proc, int(proc.stdout.readline())
    except BaseException:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise

def _stopped(proc: subprocess.Popen[bytes], child: int) -> bool:
    try:
        os.kill(child, 0)
    except ProcessLookupError:
        return proc.returncode in (-signal.SIGTERM, -signal.SIGKILL)
    return False

def _cleanup(proc: subprocess.Popen[bytes], child: int, grace: float) -> None:
    if not _stopped(proc, child):
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=grace)

def _stop_probe(data: bytes, cancel: bool) -> ProbeResponse:
    event = threading.Event()
    defaults = {} if cancel else {"office_timeout_s": AttachmentSettings().stdin_kill_grace_s}
    settings = replace(settings_from_mapping(defaults, os.environ), office_enabled=True)
    children: list[tuple[subprocess.Popen[bytes], int]] = []
    recorded: list[tuple[str, ...]] = []

    def launch(argv: list[str], *, cwd: Path, env: Mapping[str, str], **kwargs: object) -> subprocess.Popen[bytes]:
        if kwargs.get("start_new_session") is not True:
            raise ValueError("missing process group")
        recorded.append(tuple(argv))
        tree = _launch(recorded[-1], cwd, env, settings.office_timeout_s)
        children.append(tree)
        if cancel:
            event.set()
        return tree[0]

    with tempfile.TemporaryDirectory() as root:
        jobs = SimpleNamespace(mkdtemp=partial(tempfile.mkdtemp, dir=root))
        runner = SimpleNamespace(Popen=launch, DEVNULL=subprocess.DEVNULL, check_output=subprocess.check_output,
                                 SubprocessError=subprocess.SubprocessError)
        try:
            with patch.object(office_converter, "subprocess", runner), patch.object(office_converter, "tempfile", jobs):
                office_converter.convert_office(data, PPTX_MIME, settings, event)
        except AttachmentError as error:
            expected = ("client_disconnected", 499, "") if cancel else ("office_conversion_failed", 422, "timeout")
            stopped = len(recorded) == len(children) == 1 and _stopped(*children[0]) and not os.listdir(root)
            valid = stopped and (error.code, error.http_status, error.detail) == expected
            return ProbeResponse(error.http_status, valid, error.code)
        finally:
            for proc, child in children:
                _cleanup(proc, child, settings.stdin_kill_grace_s)
    return ProbeResponse(200, False)
