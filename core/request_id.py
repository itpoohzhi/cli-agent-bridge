from __future__ import annotations

import re
import secrets
import string
import uuid
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import Any, Final

HEADER: Final[str] = "X-Request-Id"
REQUEST_ID_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{7,63}\Z")
current_request_id: ContextVar[str | None] = ContextVar("current_request_id", default=None)
_TRACE_CHARS: Final[frozenset[str]] = frozenset(string.ascii_letters + string.digits + "_.-")
_EXT_CHARS: Final[frozenset[str]] = _TRACE_CHARS | frozenset(":")
Reject = Callable[[str, str, int], None]


def generate(mode: str = "off", *, prefix: str = "req_", max_len: int = 64) -> str:
    rand = uuid.uuid4().hex[: min(12, max_len)] if mode == "off" else secrets.token_hex(8)
    return prefix[: max(0, max_len - len(rand))] + rand


def is_valid(value: object, *, allow_colon: bool = True) -> bool:
    return isinstance(value, str) and bool(REQUEST_ID_RE.fullmatch(value)) and (allow_colon or ":" not in value)


def extract(headers: Mapping[str, Any] | None, mode: str = "off") -> str | None:
    if headers is None:
        return None
    for key, val in headers.items():
        if key.lower() == "x-request-id":
            return val if is_valid(val, allow_colon=(mode != "off")) else None
    return None


def ensure(headers: Mapping[str, Any] | None, mode: str = "off") -> str:
    found = extract(headers, mode)
    return found if found is not None else generate(mode)


def sanitize_trace_id(value: object, max_len: int = 64) -> str | None:
    if isinstance(value, str) and 1 <= len(value) <= max_len and all(c in _TRACE_CHARS for c in value):
        return value
    return None


def sanitize_upstream_request_id(value: object, max_len: int = 128) -> str:
    if isinstance(value, str) and 1 <= len(value) <= max_len and all(c in _EXT_CHARS for c in value):
        return value
    return ""


def _resolve_field(
    lowered: Mapping[str, str], req: Mapping[str, Any], field_hdr: tuple[str, str],
    max_len: int, on_reject: Reject | None,
) -> tuple[str | None, str]:
    field, header_name = field_hdr
    extra = req.get("extra_body")
    extra_map = extra if isinstance(extra, Mapping) else {}
    for source, values, name in (
        ("header", lowered, header_name.lower()),
        ("extra_body", extra_map, field),
        ("body", req, field),
    ):
        if name not in values:
            continue
        value = values[name]
        clean = sanitize_trace_id(value, max_len)
        if clean is not None:
            return clean, source
        if on_reject is not None:
            on_reject(field, source, len(value) if isinstance(value, (str, list, dict)) else 0)
    return None, "generated"


def resolve_trace_fields(
    headers: Mapping[str, str], req: Mapping[str, Any], *,
    opts: Mapping[str, Any] | None = None, on_reject: Reject | None = None,
) -> tuple[str, str | None, str]:
    cfg = opts or {}
    max_len = int(cfg.get("max_len", 64))
    prefix = str(cfg.get("prefix", "req_"))
    req_hdr = str(cfg.get("req_header", HEADER))
    sub_hdr = str(cfg.get("sub_header", "X-Subagent-Id"))
    lowered = {k.lower(): v for k, v in headers.items()}
    rid, source = _resolve_field(lowered, req, ("request_id", req_hdr), max_len, on_reject)
    sid, _ = _resolve_field(lowered, req, ("subagent_id", sub_hdr), max_len, on_reject)
    if rid is None:
        rid = generate("off", prefix=prefix, max_len=max_len)
        source = "generated"
    return rid, sid, source
