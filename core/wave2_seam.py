from __future__ import annotations

import functools
import os
from collections.abc import Callable, Mapping
from contextvars import Token
from pathlib import Path
from typing import Any, TypeVar

from core import config_lock, spi_v2_views
from core.error_code_v2 import rewrite_error_payload
from core.request_id import HEADER, current_request_id, ensure, extract, generate
from core.request_id import resolve_trace_fields as _rid_resolve_trace_fields
from core.wave2_flags import (
    FLAG_CONFIG_LOCK_MODE,
    FLAG_ERROR_CODE_V2,
    FLAG_REQUEST_ID_V2,
    FLAG_SPI_V2_MODE,
    resolved_mode,
)

T = TypeVar("T")


def begin_request(headers: Mapping[str, Any] | None) -> Token[str | None] | None:
    mode = resolved_mode(FLAG_REQUEST_ID_V2)
    if mode == "off":
        return None
    rid = extract(headers, "shadow") if mode == "shadow" else ensure(headers, mode)
    return current_request_id.set(rid)


def end_request(token: Token[str | None] | None) -> None:
    if token is not None:
        current_request_id.reset(token)


def request_scope(fn: Callable[..., T]) -> Callable[..., T]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> T:
        tok = begin_request(getattr(args[0], "headers", None) if args else None)
        try:
            return fn(*args, **kwargs)
        finally:
            end_request(tok)

    return wrapper


def _with_request_id_header(
    extra_headers: dict[str, str] | None, request_mode: str
) -> dict[str, str] | None:
    if request_mode != "enforce":
        return extra_headers
    rid = current_request_id.get() or generate("enforce")
    if extra_headers is not None and any(k.lower() == HEADER.lower() for k in extra_headers):
        return extra_headers
    out = dict(extra_headers or {})
    out[HEADER] = rid
    return out


def egress(
    status: int, payload: dict[str, Any], extra_headers: dict[str, str] | None
) -> tuple[dict[str, Any], dict[str, str] | None]:
    if all(resolved_mode(f) == "off" for f in (FLAG_ERROR_CODE_V2, FLAG_REQUEST_ID_V2)):
        return payload, extra_headers
    payload = rewrite_error_payload(status, payload)
    return payload, _with_request_id_header(extra_headers, resolved_mode(FLAG_REQUEST_ID_V2))


def sse_headers() -> list[tuple[str, str]]:
    mode = resolved_mode(FLAG_REQUEST_ID_V2)
    if mode != "enforce":
        return []
    rid = current_request_id.get() or generate("enforce")
    return [(HEADER, rid)]


def resolve_trace_fields(
    headers: Mapping[str, str], req: Mapping[str, Any], *,
    opts: Mapping[str, Any] | None = None, on_reject: Any = None,
) -> tuple[str, str | None, str]:
    mode = resolved_mode(FLAG_REQUEST_ID_V2)
    if mode == "off":
        return _rid_resolve_trace_fields(headers, req, opts=opts, on_reject=on_reject)
    return _rid_resolve_trace_fields(headers, req, opts=opts, on_reject=on_reject, mode=mode)


def startup(fleet_path: Path, lock_path: Path, providers_dir: Path) -> dict[str, Any]:
    if all(resolved_mode(f) == "off" for f in (FLAG_CONFIG_LOCK_MODE, FLAG_SPI_V2_MODE)):
        return {"skipped": True}
    lock_rep = config_lock.startup(fleet_path, lock_path, providers_dir)
    backends = spi_v2_views.validate_backends(
        os.environ.get("BRIDGE_SPI_V2_BACKENDS"), resolved_mode(FLAG_SPI_V2_MODE)
    )
    return {"skipped": False, "lock": lock_rep, "spi_v2_backends": backends}
