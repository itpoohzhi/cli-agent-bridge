from __future__ import annotations

from typing import Any

from core.wave2_flags import FLAG_ERROR_CODE_V2, resolved_mode


def rewrite_error_payload(status: int, payload: dict[str, Any]) -> dict[str, Any]:
    mode = resolved_mode(FLAG_ERROR_CODE_V2)
    if mode == "off":
        return payload
    return payload


def reject_code(status: int, reason: str, legacy_code: str | int) -> str | int:
    mode = resolved_mode(FLAG_ERROR_CODE_V2)
    if mode == "off":
        return legacy_code
    return legacy_code


def event_code(status: int, kind: str) -> str:
    mode = resolved_mode(FLAG_ERROR_CODE_V2)
    if mode == "off":
        return kind
    return kind
