from __future__ import annotations

import functools
import os
from collections.abc import Callable, Mapping
from contextvars import Token
from pathlib import Path
from typing import Any, TypeVar

from core import config_lock, spi_v2_views
from core.error_code_v2 import rewrite_error_payload
from core.request_id import HEADER, current_request_id, ensure, generate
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
    return current_request_id.set(ensure(headers, mode))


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


def egress(
    status: int, payload: dict[str, Any], extra_headers: dict[str, str] | None
) -> tuple[dict[str, Any], dict[str, str] | None]:
    if all(resolved_mode(f) == "off" for f in (FLAG_ERROR_CODE_V2, FLAG_REQUEST_ID_V2)):
        return payload, extra_headers
    out_headers = extra_headers
    if status >= 400 and resolved_mode(FLAG_ERROR_CODE_V2) != "off":
        payload = rewrite_error_payload(status, payload)
    request_mode = resolved_mode(FLAG_REQUEST_ID_V2)
    if request_mode != "off":
        rid = current_request_id.get()
        if rid is None and request_mode == "enforce":
            rid = generate("enforce")
        has_header = extra_headers is not None and any(
            key.lower() == HEADER.lower() for key in extra_headers
        )
        if rid is not None and not has_header:
            out_headers = dict(extra_headers or {})
            out_headers[HEADER] = rid
    return payload, out_headers


def sse_headers() -> list[tuple[str, str]]:
    mode = resolved_mode(FLAG_REQUEST_ID_V2)
    if mode == "off":
        return []
    rid = current_request_id.get()
    if rid is None and mode == "enforce":
        rid = generate("enforce")
    return [(HEADER, rid)] if rid is not None else []


def startup(fleet_path: Path, lock_path: Path, providers_dir: Path) -> dict[str, Any]:
    if all(resolved_mode(f) == "off" for f in (FLAG_CONFIG_LOCK_MODE, FLAG_SPI_V2_MODE)):
        return {"skipped": True}
    lock_rep = config_lock.startup(fleet_path, lock_path, providers_dir)
    backends = spi_v2_views.validate_backends(
        os.environ.get("BRIDGE_SPI_V2_BACKENDS"), resolved_mode(FLAG_SPI_V2_MODE)
    )
    return {"skipped": False, "lock": lock_rep, "spi_v2_backends": backends}
