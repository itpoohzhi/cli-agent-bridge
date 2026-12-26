#!/usr/bin/env python3
"""P6/P7. Локальные проверки вложений и опциональная проверка через Zero-Canon."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.message import Message
from http.client import HTTPException
from pathlib import Path
from urllib import error as urlerror, request as http
from urllib.parse import urlsplit
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import attachment_pdf, office_converter
from core.attachment_container import inspect_ooxml_container
from core.attachment_contract import (
    ATTACHMENT_ERROR_STATUS, PDF_MIME, PPTX_MIME, AttachmentBlock, AttachmentError,
    AttachmentSet, AttachmentSettings, settings_from_mapping)
from core.attachment_ingress_parser import parse_attachment_source_blocks
from core.attachment_validation import validate_attachment_set
from core.delivery_methods import coerce_claude_attachments
from core.runtime_build_info import UNKNOWN, resolve_git_head_sha
from core.runtime_env import positive_int
from core.stdio_resident.claude_attachment_wire import encode_attachment_block, encode_attachment_turn
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.proxy_policy import NoRedirectHandler, ensure_loopback_url, resolve_proxy_timeout_s
from core.tool_block_telemetry import reject_duplicate_json_keys
from scripts.attachment_probe_support import (
    _LOCAL, _PIXELS, ProbePart, ProbeReceipt, ProbeRequest, ProbeResponse,
    _object, _part as _part, _pptx as _pptx, _rollback, _sample, _stop_probe, _zero_canon)
from scripts.capability_probe import DEFAULT_HUB_URL, REPO_ROOT, mask_secret

__all__ = ("main",)
_ON = replace(settings_from_mapping({}, os.environ), enabled=True, inline_enabled=True,
              documents_enabled=True, office_enabled=True)

def _has_marker(data: bytes, settings: AttachmentSettings) -> bool:
    # LibreOffice embeds a subset font. Decode the fixture's single-byte TJ glyphs via ToUnicode.
    remaining = settings.max_pdf_objstm_bytes
    glyphs, cmap = bytearray(), dict[int, str]()
    for _, entries, raw in attachment_pdf._sections(data, attachment_pdf.PdfScan(settings.max_pdf_pages), attachment_pdf.XrefState(), set()):
        stream, remaining = (attachment_pdf.decode_stream(entries, raw, remaining) if entries.get(b"/Filter") == b"/FlateDecode"
                             else (bytes(raw), remaining - len(raw)))
        if remaining < 0 or b"CAB71" in stream:
            return remaining >= 0
        if b"beginbfchar" in stream:
            cmap.update((int(k, 16), chr(int(v, 16))) for k, v in re.findall(rb"<(..)>\s+<(.{4})>", stream))
        for run in re.findall(rb"\[([^]]+)\]\s*TJ", stream):
            glyphs.extend(bytes.fromhex(b"".join(re.findall(rb"<([a-fA-F0-9]+)>", run)).decode()))
    return "CAB71" in "".join(cmap.get(g, "?") for g in glyphs)

def _convert(data: bytes, mime: str, settings: AttachmentSettings) -> AttachmentBlock:
    block = office_converter.convert_office(data, mime, settings)
    expected = (PDF_MIME, "converted", 1, hashlib.sha256(data).hexdigest())
    actual = block.mime, block.origin, block.page_count, block.origin_sha256
    if actual != expected or not _has_marker(block.data, settings):
        raise ValueError("invalid conversion provenance or marker")
    return block

def _roundtrip(files: AttachmentSet, reject: bool) -> ProbeResponse:
    if files.blocks[0].mime == PPTX_MIME:
        if inspect_ooxml_container(files.blocks[0].data, PPTX_MIME, _ON).slide_count != 1:
            return ProbeResponse(422, False)
        files = coerce_claude_attachments(files, _ON, _convert)
    driver = ClaudeStreamJsonDriver()
    argv = driver.build_zero_canon_argv(driver.build_argv(["claude"], {"review_profile": "Zero-Canon"}))
    wire = encode_attachment_turn("OK", files, {"suppress_builtin_tools": True, "cli_argv": argv}, _ON)
    content = _object(_object(json.loads(wire))["message"])["content"]
    block = files.blocks[0]
    source = {"type": "base64", "media_type": block.mime, "data": base64.b64encode(block.data).decode("ascii")}
    valid = (block.width, block.height) == (1, 1) if block.kind == "image" else block.page_count == 1
    expected = [{"type": "text", "text": "OK"}, {"type": block.kind, "source": source}]
    return ProbeResponse(200, valid and content == expected and not reject)

def _local(request: ProbeRequest, sample: ProbePart) -> ProbeResponse:
    part = sample.wire()
    if request.case == "rollback":
        return _rollback(part)
    blocks = parse_attachment_source_blocks([part])
    files = validate_attachment_set(blocks, _ON, frozenset(_ON.allowed_image_types))
    block = files.blocks[0]
    if request.case == "soffice-timeout":
        timeout, cancel = _stop_probe(block.data, False), _stop_probe(block.data, True)
        return cancel if not cancel.passed else timeout
    if request.case == "zero-canon":
        return _zero_canon(files, request)
    if request.case != "raw-pptx":
        return _roundtrip(files, request.expect_reject)
    try:
        encode_attachment_block(block)
    except AttachmentError as error:
        match = (error.code, error.http_status) == ("office_conversion_failed", 422)
        return ProbeResponse(error.http_status, match and request.expect_reject, error.code)
    return ProbeResponse(200, False)

def resolve_api_key() -> str:
    return os.environ.get("BRIDGE_KEY") or os.environ.get("HUB_API_KEY") or ""

def _binary_sha256() -> str | None:
    path = shutil.which(os.environ.get("CLAUDE_P_BRIDGE_BIN") or "claude")
    if path:
        with open(path, "rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    return None

def _catalog_matches(request: ProbeRequest, binary: str | None) -> bool:
    fleet = _object(json.loads((REPO_ROOT / "fleet.json").read_bytes()))
    backend = _object(_object(fleet["backends"])["claude-p"])
    models = fleet["models"]
    if not binary or binary != _object(backend["technical_ref"])["binary_sha256"] or not isinstance(models, list):
        return False
    return any(m.get("id") == request.model and m.get("backend") == "claude-p" for m in map(_object, models))

def _endpoint(url: str) -> str:
    base = ensure_loopback_url(url)
    parsed = urlsplit(base)
    if parsed.username is not None or not parsed.port or parsed.query or parsed.fragment or parsed.path != "/v1":
        raise ValueError("invalid hub endpoint")
    return base

@dataclass(frozen=True, slots=True)
class WireMessage:
    content: str
@dataclass(frozen=True, slots=True)
class WireRequestBody:
    model: str
    message: WireMessage
    part: ProbePart
    effort: str | None
    def to_dict(self) -> dict[str, object]:
        content = [{"type": "text", "text": self.message.content}, self.part.wire()]
        extra = {"reasoning_effort": self.effort} if self.effort is not None else {}
        return {"model": self.model, "messages": [{"role": "user", "content": content}], "stream": False, **extra}
@dataclass(frozen=True, slots=True)
class WireChoice:
    message: WireMessage
@dataclass(frozen=True, slots=True)
class WireErrorBody:
    code: str
@dataclass(frozen=True, slots=True)
class WireServerIdentity:
    model: frozenset[str]
    backend: frozenset[str]
    binary_sha256: frozenset[str]
    effort: frozenset[str]
    git_head_sha: frozenset[str]
    body_model: str | None = None
@dataclass(frozen=True, slots=True)
class WireResponse:
    status: int
    identity: WireServerIdentity
    choices: tuple[WireChoice, ...]
    error: WireErrorBody | None
    header_request_id: str | None
    request_id: str | None
    metadata_request_id: str | None

def _http_request(request: ProbeRequest, part: ProbePart) -> http.Request:
    url = _endpoint(request.hub_url)
    prompt = "Name the pixel color in one English word." if request.case in _PIXELS else "Return only the code in the document."
    body = WireRequestBody(request.model, WireMessage(prompt), part, request.effort)
    headers = {"Content-Type": "application/json", "X-Review-Profile": "Zero-Canon",
               "X-Subagent-Id": "attach-probe-" + hashlib.sha256(uuid4().bytes).hexdigest()[:16]}
    if url == _endpoint(os.environ.get("HUB_BRIDGE_URL", DEFAULT_HUB_URL)) and (key := resolve_api_key()):
        headers["Authorization"] = "Bearer " + key
    return http.Request(url + "/chat/completions", json.dumps(body.to_dict()).encode(), headers)

def _identity(request: ProbeRequest, proof: WireServerIdentity, binary: str) -> bool:
    git_ok = not proof.git_head_sha or (UNKNOWN not in proof.git_head_sha and proof.git_head_sha == {resolve_git_head_sha(REPO_ROOT)})
    return all((git_ok, request.expect_reject or proof.body_model == request.model, proof.model == {request.model},
                proof.backend == {"claude-p"}, proof.binary_sha256 == {binary}, request.effort is None or proof.effort == {request.effort}))

def _judge(request: ProbeRequest, response: WireResponse) -> ProbeResponse:
    status = response.status
    if request.expect_reject:
        code = response.error.code if response.error else ""
        valid = status in (403, 413, 415, 422, 503) and ATTACHMENT_ERROR_STATUS.get(code) == status
        return ProbeResponse(status, valid, code if valid else "")
    expected = "red" if request.case in _PIXELS else "cab71"
    answer = response.choices[0].message.content if response.choices else ""
    return ProbeResponse(status, status == 200 and answer.strip().lower() == expected)

def _live(request: ProbeRequest, part: ProbePart, binary: str) -> ProbeResponse:
    opener = http.build_opener(http.ProxyHandler({}), NoRedirectHandler())
    limit = positive_int(os.environ, "BRIDGE_PROBE_MAX_BYTES", _ON.max_body_bytes)
    try:
        response = opener.open(_http_request(request, part), timeout=resolve_proxy_timeout_s(None))
    except urlerror.HTTPError as error:
        response = error
    with response:
        status, raw = response.getcode(), response.read(limit + 1)
        if type(status) is not int or len(raw) > limit:
            return ProbeResponse(0, False)
        return _decode_response(request, binary, status, response.headers, raw)

def _string(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected nonempty string")
    return value

def _choice(value: object) -> WireChoice:
    choice = _object(value)
    message = _object(choice["message"])
    if (message.get("role", "assistant") != "assistant" or type(choice.get("index", 0)) is not int
            or not isinstance(choice.get("finish_reason", ""), str)):
        raise ValueError("invalid choice")
    return WireChoice(WireMessage(_string(message["content"])))

def _response(status: int, headers: Mapping[str, object], doc: Mapping[str, object]) -> WireResponse:
    if status == 200 and "model" not in doc:
        raise ValueError("missing body model")
    metadata = _object(doc.get("metadata", {}))
    def optional(source: Mapping[str, object], key: str = "request_id") -> str | None:
        return _string(source[key]) if key in source else None
    def values(field: str) -> frozenset[str]:
        key = "x-bridge-" + field.replace("_", "-")
        return frozenset(_string(src[k]) for src, k in ((doc, field), (metadata, field), (headers, key)) if k in src)
    proof = WireServerIdentity(values("model"), values("backend"), values("binary_sha256"),
                               values("effort") | values("reasoning_effort"), values("git_head_sha"), optional(doc, "model"))
    choices = doc.get("choices", [])
    if not isinstance(choices, list) or ("choices" in doc) == ("error" in doc) or bool(choices) != ("choices" in doc):
        raise ValueError("invalid response")
    failure = _object(doc.get("error", {}))
    for key in ("message", "type"):
        optional(failure, key)
    error = WireErrorBody(_string(failure["code"])) if "error" in doc else None
    return WireResponse(status, proof, tuple(map(_choice, choices)), error,
                        optional(headers, "x-request-id"), optional(doc), optional(metadata))

def _decode_response(request: ProbeRequest, binary: str, status: int,
                     headers: Mapping[str, str] | Message, raw: bytes) -> ProbeResponse:
    try:
        normalized = reject_duplicate_json_keys([(k.lower(), v) for k, v in headers.items() if k.lower().startswith(("x-bridge-", "x-request-id"))])
        response = _response(status, normalized, _object(json.loads(raw, object_pairs_hook=reject_duplicate_json_keys)))
        (rid,) = {response.header_request_id, response.request_id, response.metadata_request_id} - {None}
        if not rid or "[MASKED]" in rid or mask_secret(rid, resolve_api_key()) != rid:
            raise ValueError("unsafe request id")
        if not _identity(request, response.identity, binary):
            return ProbeResponse(status, False, request_id=rid)
        return replace(_judge(request, response), request_id=rid)
    except (ValueError, TypeError, LookupError, RecursionError):
        return ProbeResponse(status, False)

def _parse(argv: Sequence[str] | None) -> ProbeRequest:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=(*_PIXELS, "pdf", "pptx", *_LOCAL))
    parser.add_argument("--expect-reject", action="store_true", help="require typed rejection (use for raw-pptx)")
    parser.add_argument("--expect-cleanup", action="store_true", help="require cleanup on timeout and cancellation")
    parser.add_argument("--rollback-drill", action="store_true")
    parser.add_argument("--effort")
    parser.add_argument("--model", default="claude-sonnet-5-6")
    parser.add_argument("--hub-url", default=os.environ.get("HUB_BRIDGE_URL", DEFAULT_HUB_URL))
    parser.add_argument("--live", action="store_true", help="POST to loopback hub for image, PDF or PPTX")
    args = parser.parse_args(argv)
    if args.rollback_drill:
        if args.case not in (None, "rollback"):
            parser.error("--rollback-drill conflicts with --case")
        args.case = "rollback"
    if not args.case:
        parser.error("--case or --rollback-drill required")
    if args.live and args.case in _LOCAL:
        parser.error("this case requires local execution")
    if args.expect_cleanup and args.case != "soffice-timeout":
        parser.error("--expect-cleanup requires --case soffice-timeout")
    return ProbeRequest(args.case, args.model, args.effort, args.hub_url, args.live, args.expect_reject, args.expect_cleanup)

def main(argv: Sequence[str] | None = None) -> int:
    request = _parse(argv)
    part = ProbePart(*_sample(request.case))
    binary = None
    try:
        binary = _binary_sha256() if request.live else None
        if request.live and not _catalog_matches(request, binary):
            raise ValueError("catalog identity mismatch")
        result = _live(request, part, binary) if binary else _local(request, part)
    except AttachmentError as error:
        result = ProbeResponse(error.http_status, False, error.code)
    except (OSError, ValueError, RuntimeError, HTTPException, LookupError, TypeError, subprocess.SubprocessError):
        result = ProbeResponse(0, False)
    receipt = ProbeReceipt(request.case, request.model, result.status, "pass" if result.passed else "fail",
                           hashlib.sha256(part.data).hexdigest(), binary, datetime.now(timezone.utc).isoformat(),
                           request.live, request.effort, result.request_id, result.code or None, result.canary_hits)
    sys.stdout.write(json.dumps(receipt.to_dict(), sort_keys=True) + "\n")
    return int(not result.passed)

if __name__ == "__main__":
    sys.exit(main())
