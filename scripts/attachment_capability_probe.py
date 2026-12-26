#!/usr/bin/env python3
"""P6/P7. Локальные проверки вложений и опциональная проверка через Zero-Canon."""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import office_converter
from core.attachment_container import inspect_ooxml_container
from core.attachment_contract import ATTACHMENT_ERROR_STATUS, AttachmentError, AttachmentSet, AttachmentSettings
from core.attachment_validation import validate_attachment_set
from core.backend_adapter import InlineAttachmentIngress
from core.delivery_methods import PPTX_MIME, attachment_set_scope, coerce_claude_attachments
from core.runtime_env import positive_int
from core.stdio_resident.claude_attachment_wire import encode_attachment_block, encode_attachment_turn
from core.stdio_resident.proxy_policy import NoRedirectHandler, ensure_loopback_url, resolve_proxy_timeout_s

__all__ = ("main",)
_ON = AttachmentSettings(enabled=True, inline_enabled=True, documents_enabled=True, office_enabled=True)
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
    if case in ("pptx", "raw-pptx", "soffice-timeout"):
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
class _Result:
    status: int
    passed: bool
    code: str = ""

def _rollback(part: Mapping[str, object]) -> None:
    off = AttachmentSettings(enabled=False, inline_enabled=True)
    @InlineAttachmentIngress().wrap_collector(lambda: {"image_limits": asdict(off)}, {}, {})
    def collect(request: Mapping[str, object], model: Mapping[str, object], effort: str) -> list[Mapping[str, str | bytes]]:
        raise RuntimeError("unexpected legacy fallback")

    model = {"images": {"method": "claude-inline-image"}}
    content: list[Mapping[str, object]] = [{"type": "text", "text": "OK"}]
    request = {"messages": [{"role": "user", "content": content}]}
    with attachment_set_scope():
        try:
            wire = encode_attachment_turn("OK", AttachmentSet(), settings=off)
            if collect(request, model, "") or json.loads(wire)["message"]["content"] != "OK":
                raise RuntimeError("text regression")
        except AttachmentError as error:
            raise RuntimeError("text rejected") from error
        content.append(part)
        collect(request, model, "")

def _stopped(proc: subprocess.Popen[bytes], job: Path) -> bool:
    killed = proc.returncode in (-signal.SIGTERM, -signal.SIGKILL)
    return killed and job.name.startswith("cab-office-") and not job.exists()

def _stop_probe(data: bytes, cancel: bool) -> _Result:
    """Подменяем только запуск soffice. Сигналы, wait и cleanup выполняет конвертер."""
    event = threading.Event()
    settings = _ON if cancel else replace(_ON, office_timeout_s=0.0)
    children: list[tuple[subprocess.Popen[bytes], Path]] = []

    def launch(argv: list[str], *, cwd: Path, env: Mapping[str, str], **_: object) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import signal; signal.pause()"],
                                cwd=cwd, env=env, start_new_session=True, stdin=subprocess.DEVNULL)
        children.append((proc, cwd))
        if cancel:
            event.set()
        return proc

    try:
        with (patch.object(office_converter, "verify_sandbox_self_test", return_value=True),
              patch.object(office_converter, "subprocess", DEVNULL=subprocess.DEVNULL) as runner):
            runner.Popen.side_effect = launch
            office_converter.convert_office(data, PPTX_MIME, settings, event)
    except AttachmentError as error:
        expected = ("client_disconnected", 499, "") if cancel else ("office_conversion_failed", 422, "timeout")
        stopped = len(children) == 1 and _stopped(*children[0])
        return _Result(error.http_status, stopped and (error.code, error.http_status, error.detail) == expected, error.code)
    finally:
        for proc, _ in children:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=settings.stdin_kill_grace_s)
    return _Result(200, False)

def _roundtrip(files: AttachmentSet, reject: bool) -> _Result:
    if files.blocks[0].mime == PPTX_MIME:
        if inspect_ooxml_container(files.blocks[0].data, PPTX_MIME, _ON).slide_count != 1:
            return _Result(422, False)
        pdf = validate_attachment_set([_part("application/pdf", _pdf())], _ON, frozenset())
        files = coerce_claude_attachments(files, _ON, lambda *_: pdf.blocks[0])
    wire = encode_attachment_turn("OK", files, {"suppress_builtin_tools": True}, _ON)
    source = json.loads(wire)["message"]["content"][-1]["source"]
    block = files.blocks[0]
    valid = (block.width, block.height) == (1, 1) if block.kind == "image" else block.page_count == 1
    intact = source["media_type"] == block.mime and base64.b64decode(source["data"], validate=True) == block.data
    return _Result(200, valid and intact and not reject)

def _local(case: str, part: Mapping[str, object], reject: bool) -> _Result:
    files = validate_attachment_set([part], _ON, frozenset(_ON.allowed_image_types))
    block = files.blocks[0]
    if case == "soffice-timeout":
        timeout, cancel = _stop_probe(block.data, False), _stop_probe(block.data, True)
        return cancel if not cancel.passed else timeout
    expected = {"raw-pptx": ("office_conversion_failed", 422), "zero-canon": ("zero_canon_required", 403),
                "rollback": ("office_converter_disabled", 503)}
    try:
        if case == "rollback":
            _rollback(part)
        elif case == "raw-pptx":
            encode_attachment_block(block)
        elif case == "zero-canon":
            encode_attachment_turn("OK", files, {"suppress_builtin_tools": False})
        else:
            return _roundtrip(files, reject)
    except AttachmentError as error:
        match = expected.get(case) == (error.code, error.http_status)
        return _Result(error.http_status, match and (reject or case != "raw-pptx"), error.code)
    return _Result(200, False)

def resolve_api_key() -> str:
    return os.environ.get("BRIDGE_KEY") or os.environ.get("HUB_API_KEY") or ""

def _binary_sha256() -> str | None:
    path = shutil.which(os.environ.get("CLAUDE_P_BRIDGE_BIN") or "claude")
    if path:
        with open(path, "rb") as stream:
            digest = hashlib.sha256()
            while chunk := stream.read(io.DEFAULT_BUFFER_SIZE):
                digest.update(chunk)
            return digest.hexdigest()
    return None

def _live(args: argparse.Namespace, part: Mapping[str, object]) -> _Result:
    url = ensure_loopback_url(args.hub_url) + "/chat/completions"
    image = args.case in _PIXELS
    prompt = "Name the pixel color in one English word." if image else "Return only the code in the document."
    content = [{"type": "text", "text": prompt}, part]
    body = {"model": args.model, "messages": [{"role": "user", "content": content}], "stream": False}
    headers = {"Content-Type": "application/json", "X-Review-Profile": "Zero-Canon",
               "X-Subagent-Id": "attach-probe-" + hashlib.sha256(uuid4().bytes).hexdigest()[:16]}
    if key := resolve_api_key():
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirectHandler())
    limit = positive_int(os.environ, "BRIDGE_PROBE_MAX_BYTES", _ON.max_body_bytes)
    try:
        with opener.open(request, timeout=resolve_proxy_timeout_s(None)) as response:
            status, raw = response.status, response.read(limit + 1)
    except urllib.error.HTTPError as error:
        with error:
            status, raw = error.code, error.read(limit + 1)
    if len(raw) > limit:
        return _Result(status, False)
    return _judge(status, raw, image, args.expect_reject)

def _judge(status: int, raw: bytes, image: bool, reject: bool) -> _Result:
    try:
        doc = json.loads(raw)
        if reject:
            code = doc["error"]["code"]
            matched = status in (403, 413, 415, 422, 503) and ATTACHMENT_ERROR_STATUS.get(code) == status
            return _Result(status, matched, code if matched else "")
        answer = doc["choices"][0]["message"]["content"]
    except (ValueError, TypeError, LookupError):
        return _Result(status, False)
    expected = "red" if image else "cab71"
    return _Result(status, status == 200 and isinstance(answer, str) and answer.strip().lower() == expected)

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True, choices=(*_PIXELS, "pdf", "pptx", *_LOCAL))
    parser.add_argument("--expect-reject", action="store_true", help="require typed rejection (use for raw-pptx)")
    parser.add_argument("--model", default="claude-sonnet-5-6")
    parser.add_argument("--hub-url", default="http://127.0.0.1:9882/v1")
    parser.add_argument("--live", action="store_true", help="POST to loopback hub for image, PDF or PPTX")
    args = parser.parse_args(argv)
    if args.live and args.case in _LOCAL:
        parser.error("this case requires local execution")
    mime, data = _sample(args.case)
    part = _part(mime, data)
    binary = None
    try:
        binary = _binary_sha256() if args.live else None
        result = _live(args, part) if args.live else _local(args.case, part, args.expect_reject)
    except (OSError, ValueError, RuntimeError, HTTPException, LookupError, TypeError, subprocess.SubprocessError):
        result = _Result(0, False)
    receipt = {"schema": "attachment-probe-receipt/1", "case": args.case, "model": args.model,
               "status": result.status, "verdict": "pass" if result.passed else "fail",
               "sha256": hashlib.sha256(data).hexdigest(), "binary_sha256": binary,
               "verified_at": datetime.now(timezone.utc).isoformat(), "live": args.live}
    if result.code:
        receipt["code"] = result.code
    print(json.dumps(receipt, sort_keys=True))
    return int(not result.passed)

if __name__ == "__main__":
    sys.exit(main())
