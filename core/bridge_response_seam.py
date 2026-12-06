from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Mapping

from core.error_code_v2 import rewrite_error_payload
from core.request_id import HEADER, current_request_id, ensure
from core.wave2_flags import FLAG_ERROR_CODE_V2, FLAG_REQUEST_ID_V2, resolved_mode


_TURN_HEADERS: ContextVar[dict[str, str] | None] = ContextVar("turn_response_headers", default=None)


def set_turn_response_headers(headers: Mapping[str, str] | None) -> None:
    copied = {key: value for key, value in headers.items() if key and value} if headers else {}
    _TURN_HEADERS.set(copied or None)


def clear_turn_response_headers() -> None:
    _TURN_HEADERS.set(None)


def consume_turn_response_headers() -> dict[str, str]:
    headers = _TURN_HEADERS.get()
    clear_turn_response_headers()
    return dict(headers) if headers else {}


def _inject_request_id(
    out_headers: dict[str, str], req_headers: Mapping[str, str] | None, rid_mode: str
) -> None:
    if rid_mode != "enforce":
        return
    if any(key.lower() == HEADER.lower() for key in out_headers):
        return
    out_headers[HEADER] = current_request_id.get() or ensure(req_headers, rid_mode)


def finalize(
    status: int,
    payload: dict[str, Any],
    headers: Mapping[str, str] | None = None,
    *,
    req_headers: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    turn_headers = consume_turn_response_headers()
    base_headers = dict(headers) if headers else {}
    seen = {key.lower() for key in base_headers}
    for key, value in turn_headers.items():
        if key.lower() not in seen:
            base_headers[key] = value
            seen.add(key.lower())
    if all(resolved_mode(f) == "off" for f in (FLAG_ERROR_CODE_V2, FLAG_REQUEST_ID_V2)):
        return payload, base_headers
    if status >= 400 and resolved_mode(FLAG_ERROR_CODE_V2) != "off":
        payload = rewrite_error_payload(status, payload)
    out_headers = base_headers
    _inject_request_id(out_headers, req_headers, resolved_mode(FLAG_REQUEST_ID_V2))
    return payload, out_headers


def send_json(
    handler: Any, code: int, payload: dict[str, Any], hdrs: Mapping[str, str]
) -> None:
    import json

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(int(code))
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    for name, value in hdrs.items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
