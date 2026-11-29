"""Recursive fail-closed UTF-8 lone-surrogate guard for request payloads and transcription (B-03 / OPEN-05)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from core.runtime_env import positive_int

SURROGATE_GUARD_MAX_DEPTH_ENV = "BRIDGE_SURROGATE_GUARD_MAX_DEPTH"
DEFAULT_SURROGATE_GUARD_MAX_DEPTH = 256


class InvalidSurrogateError(ValueError):
    """Typed fail-closed error for lone UTF-16 surrogates (`\\ud800.. \\udfff`) in request payloads."""

    http_status: int = 400
    code: str = "invalid_unicode"

    def __init__(self, path: str, message: str | None = None) -> None:
        self.path = path
        detail = (
            message or f"Invalid lone UTF-16 surrogate in request payload at {path}"
        )
        super().__init__(detail)


def _surrogate_max_depth(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    return positive_int(
        env, SURROGATE_GUARD_MAX_DEPTH_ENV, DEFAULT_SURROGATE_GUARD_MAX_DEPTH
    )


def has_lone_surrogate(text: str) -> bool:
    """Return True iff `text` contains an unpaired UTF-16 surrogate code point."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _push_container(
    stack: list[tuple[str, Any, int]],
    path: str,
    item: Any,
    depth: int,
) -> None:
    if isinstance(item, Mapping):
        for key, value in item.items():
            key_path = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and has_lone_surrogate(key):
                raise InvalidSurrogateError(f"{path}.<key>" if path else "<key>")
            stack.append((key_path, value, depth + 1))
        return
    if isinstance(item, (list, tuple, set, frozenset)):
        for idx, elem in enumerate(item):
            elem_path = f"{path}[{idx}]" if path else f"[{idx}]"
            stack.append((elem_path, elem, depth + 1))


def validate_no_lone_surrogates(payload: Any, *, max_depth: int | None = None) -> None:
    """Recursively validate that `payload` contains no lone surrogates; raises InvalidSurrogateError."""
    limit = _surrogate_max_depth() if max_depth is None else max(1, int(max_depth))
    stack: list[tuple[str, Any, int]] = [("$", payload, 0)]
    while stack:
        path, item, depth = stack.pop()
        if isinstance(item, str):
            if has_lone_surrogate(item):
                raise InvalidSurrogateError(path)
            continue
        if isinstance(item, (Mapping, list, tuple, set, frozenset)):
            if depth >= limit:
                raise InvalidSurrogateError(
                    path,
                    f"Request payload nesting exceeds max depth ({limit}) at {path}",
                )
            _push_container(stack, path, item, depth)


def guard_route_payload(route: Any) -> bool:
    """Validate `route.request` against lone surrogates; reject HTTP 400 cleanly on violation."""
    try:
        validate_no_lone_surrogates(route.request)
    except InvalidSurrogateError as exc:
        route.reject(exc.http_status, exc.code, str(exc))
        return False
    return True


def safe_transcribe(
    route: Any,
    ctx: dict[str, Any],
    tools: list[dict[str, Any]],
    choice: Any,
    images: list[Any],
) -> dict[str, Any] | None:
    """Validate and run prompt rendering + `_transcribe`, mapping lone surrogates to clean HTTP 400."""
    host = route.host
    try:
        validate_no_lone_surrogates((ctx["messages"], tools, choice))
        ctx["prompt"] = host._messages_to_prompt(ctx["messages"], tools, choice, images)
        transcript: dict[str, Any] = host._transcribe(
            ctx["messages"], tools, choice, images
        )
    except InvalidSurrogateError as exc:
        route.reject(exc.http_status, exc.code, str(exc))
        return None
    except UnicodeEncodeError:
        route.reject(
            400, "invalid_unicode", "Invalid lone UTF-16 surrogate in request payload"
        )
        return None
    if not transcript["runnable"]:
        if ctx["route"] not in ("image", "title"):
            ctx["route"] = "fallback"
        transcript = {
            "system": None,
            "runnable": True,
            "items": [
                {
                    "role": "user",
                    "text": ctx["prompt"],
                    "digest": host._digest(ctx["prompt"]),
                }
            ],
        }
    return transcript
