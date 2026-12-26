#!/usr/bin/env python3
"""P6/P7. Локальные проверки вложений и опциональная проверка через Zero-Canon."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import office_converter
from core.attachment_container import inspect_ooxml_container
from core.attachment_contract import (
    ATTACHMENT_ERROR_STATUS, PDF_MIME, PPTX_MIME, AttachmentBlock, AttachmentError,
    AttachmentSet, AttachmentSettings, settings_from_mapping,
)
from core.attachment_ingress_parser import parse_attachment_source_blocks
from core.attachment_validation import validate_attachment_set
from core.delivery_methods import coerce_claude_attachments
from core.runtime_build_info import UNKNOWN, resolve_git_head_sha
from core.runtime_env import positive_int
from core.stdio_resident.claude_attachment_wire import encode_attachment_block, encode_attachment_turn
from core.stdio_resident.proxy_policy import NoRedirectHandler, ensure_loopback_url, resolve_proxy_timeout_s
from scripts.attachment_probe_support import (
    _LOCAL, _PIXELS, ProbePart, ProbeReceipt, ProbeRequest, ProbeResponse,
    _object, _part as _part, _pptx as _pptx, _rollback, _sample, _stop_probe, _zero_canon,
)
from scripts.capability_probe import DEFAULT_HUB_URL, REPO_ROOT, mask_secret

__all__ = ("main",)
_ON = replace(settings_from_mapping({}, os.environ), enabled=True, inline_enabled=True,
              documents_enabled=True, office_enabled=True)

def _first(value: object) -> Mapping[str, object]:
    if not isinstance(value, list) or not value:
        raise ValueError("empty or invalid array")
    return _object(value[0])

def _convert(data: bytes, mime: str, settings: AttachmentSettings) -> AttachmentBlock:
    block = office_converter.convert_office(data, mime, settings)
    expected = (PDF_MIME, "converted", 1, hashlib.sha256(data).hexdigest())
    if (block.mime, block.origin, block.page_count, block.origin_sha256) != expected:
        raise ValueError("invalid conversion provenance")
    return block

def _roundtrip(files: AttachmentSet, reject: bool) -> ProbeResponse:
    if files.blocks[0].mime == PPTX_MIME:
        if inspect_ooxml_container(files.blocks[0].data, PPTX_MIME, _ON).slide_count != 1:
            return ProbeResponse(422, False)
        files = coerce_claude_attachments(files, _ON, _convert)
    wire = encode_attachment_turn("OK", files, {"suppress_builtin_tools": True}, _ON)
    content = _object(_object(json.loads(wire))["message"])["content"]
    if not isinstance(content, list) or not content:
        return ProbeResponse(200, False)
    source = _object(_object(content[-1])["source"])
    block = files.blocks[0]
    valid = (block.width, block.height) == (1, 1) if block.kind == "image" else block.page_count == 1
    encoded = source["data"]
    intact = isinstance(encoded, str) and base64.b64decode(encoded, validate=True) == block.data
    return ProbeResponse(200, all((valid, intact, source["media_type"] == block.mime, not reject)))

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
    if not binary or binary != _object(backend["technical_ref"])["binary_sha256"]:
        return False
    models = fleet["models"]
    if not isinstance(models, list):
        return False
    return any(m.get("id") == request.model and m.get("backend") == "claude-p" for m in map(_object, models))

def _endpoint(url: str) -> str:
    base = ensure_loopback_url(url)
    parsed = urlsplit(base)
    if parsed.username is not None or not parsed.port or parsed.query or parsed.fragment or parsed.path != "/v1":
        raise ValueError("invalid hub endpoint")
    return base

def _http_request(request: ProbeRequest, part: ProbePart) -> urllib.request.Request:
    url = _endpoint(request.hub_url)
    prompt = ("Name the pixel color in one English word." if request.case in _PIXELS
              else "Return only the code in the document.")
    content = [{"type": "text", "text": prompt}, part.wire()]
    body: dict[str, object] = {"model": request.model, "messages": [{"role": "user", "content": content}], "stream": False}
    if request.effort is not None:
        body["reasoning_effort"] = request.effort
    headers = {"Content-Type": "application/json", "X-Review-Profile": "Zero-Canon",
               "X-Subagent-Id": "attach-probe-" + hashlib.sha256(uuid4().bytes).hexdigest()[:16]}
    if url == _endpoint(os.environ.get("HUB_BRIDGE_URL", DEFAULT_HUB_URL)) and (key := resolve_api_key()):
        headers["Authorization"] = "Bearer " + key
    return urllib.request.Request(url + "/chat/completions", json.dumps(body).encode(), headers)

def _identity(request: ProbeRequest, doc: Mapping[str, object], headers: Mapping[str, str], binary: str) -> bool:
    metadata = _object(doc.get("metadata", {}))
    expected = {"model": request.model, "backend": "claude-p", "binary_sha256": binary}
    if request.effort is not None:
        expected.update(effort=request.effort, reasoning_effort=request.effort)
    if any(("x-bridge-git-head-sha" in headers, "git_head_sha" in metadata, "git_head_sha" in doc)):
        expected["git_head_sha"] = resolve_git_head_sha(REPO_ROOT)
        if expected["git_head_sha"] == UNKNOWN:
            return False
    for field, value in expected.items():
        key = "x-bridge-" + field.replace("_", "-")
        if (doc.get(field, value), metadata.get(field, value), headers.get(key, value)) != (value, value, value):
            return False
    return request.expect_reject or doc.get("model") == request.model

def _judge(request: ProbeRequest, status: int, doc: Mapping[str, object]) -> ProbeResponse:
    if request.expect_reject:
        code = _object(doc["error"])["code"]
        if isinstance(code, str) and status in (403, 413, 415, 422, 503) and ATTACHMENT_ERROR_STATUS.get(code) == status:
            return ProbeResponse(status, True, code)
        return ProbeResponse(status, False)
    answer = _object(_first(doc["choices"])["message"])["content"]
    expected = "red" if request.case in _PIXELS else "cab71"
    return ProbeResponse(status, status == 200 and isinstance(answer, str) and answer.strip().lower() == expected)

def _live(request: ProbeRequest, part: ProbePart, binary: str) -> ProbeResponse:
    http = _http_request(request, part)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirectHandler())
    limit = positive_int(os.environ, "BRIDGE_PROBE_MAX_BYTES", _ON.max_body_bytes)
    try:
        response = opener.open(http, timeout=resolve_proxy_timeout_s(None))
    except urllib.error.HTTPError as error:
        response = error
    with response:
        status, raw = response.getcode(), response.read(limit + 1)
        if not isinstance(status, int):
            return ProbeResponse(0, False)
        headers = {k.lower(): v for k, v in response.headers.items()}
    return _decode_response(request, binary, status, headers, raw if len(raw) <= limit else b"")

def _request_id(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or mask_secret(value, resolve_api_key()) != value:
        return None
    return value

def _decode_response(request: ProbeRequest, binary: str, status: int, headers: Mapping[str, str],
                     raw: bytes) -> ProbeResponse:
    rid = _request_id(headers.get("x-request-id"))
    try:
        doc = _object(json.loads(raw))
        metadata = _object(doc.get("metadata", {}))
        rid = rid or _request_id(doc.get("request_id", metadata.get("request_id", doc.get("id"))))
        if not rid or not _identity(request, doc, headers, binary):
            raise ValueError("missing or inconsistent server identity")
        return replace(_judge(request, status, doc), request_id=rid)
    except (ValueError, TypeError, LookupError, RecursionError):
        return ProbeResponse(status, False, request_id=rid)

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
        if request.live:
            binary = _binary_sha256()
            if not binary or not _catalog_matches(request, binary):
                raise ValueError("catalog identity mismatch")
            result = _live(request, part, binary)
        else:
            result = _local(request, part)
    except AttachmentError as error:
        result = ProbeResponse(error.http_status, False, error.code)
    except (OSError, ValueError, RuntimeError, HTTPException, LookupError, TypeError, subprocess.SubprocessError):
        result = ProbeResponse(0, False)
    receipt = ProbeReceipt(
        case=request.case, model=request.model, status=result.status, verdict="pass" if result.passed else "fail",
        sha256=hashlib.sha256(part.data).hexdigest(), binary_sha256=binary,
        verified_at=datetime.now(timezone.utc).isoformat(), live=request.live, effort=request.effort,
        request_id=result.request_id, code=result.code or None, SESSION_PERSISTENCE_CANARY_HITS=result.canary_hits,
    )
    fields = asdict(receipt)
    for name in ("code", "effort", "SESSION_PERSISTENCE_CANARY_HITS"):
        if fields[name] is None:
            del fields[name]
    sys.stdout.write(json.dumps(fields, sort_keys=True) + "\n")
    return int(not result.passed)

if __name__ == "__main__":
    sys.exit(main())
