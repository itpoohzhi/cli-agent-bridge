"""Pure helpers for Muse ``session/start`` payloads and ``serve`` flag checks."""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from adapters.stdio_drivers.muse_codec import build_session_start_msg, uuid7

# The six flags present in the driver's ``_MUSE_SERVE_ARGS`` (``serve`` and the
# flag values such as ``meta``/``empty`` are not flags).
SUPPORTED_MUSE_SERVE_FLAGS: frozenset[str] = frozenset({
    "--provider",
    "--preset",
    "--disable-write",
    "--disable-shell",
    "--disable-request-user-input",
    "--no-session-log",
})

_DEFAULT_APPROVAL_MODE = "denyUnmatched"
_MODEL_KEYS: tuple[str, ...] = ("model_id", "model")


def resolve_model_id(ctx: Mapping[str, Any], config: Mapping[str, Any]) -> str | None:
    """Return the first non-empty stripped str model, or None (never a default).

    Precedence: ``ctx.model_id``, ``ctx.model``, ``config.model_id``, ``config.model``.
    """
    for source in (ctx, config):
        for key in _MODEL_KEYS:
            value = source.get(key)
            if isinstance(value, str) and (stripped := value.strip()):
                return stripped
    return None


def resolve_approval_mode(ctx: Mapping[str, Any], config: Mapping[str, Any]) -> str:
    """Resolve the approval mode from ctx, then config, then ``denyUnmatched``."""
    return str(ctx.get("approval_mode") or config.get("approval_mode") or _DEFAULT_APPROVAL_MODE)


def is_zero_canon(ctx: Mapping[str, Any]) -> bool:
    """Return True when the turn context requests a Zero-Canon review."""
    profile_norm = str(ctx.get("review_profile") or "").strip().lower().replace("_", "-")
    flag = str(ctx.get("zero_canon") or "").strip().lower()
    return profile_norm == "zero-canon" or flag in ("1", "true")


def build_session_start_payload(
    ctx: Mapping[str, Any],
    config: Mapping[str, Any],
    session_id: str,
    request_id: int | str,
) -> bytes | None:
    """Build the ``session/start`` line, or None when no model is configured."""
    model_id = resolve_model_id(ctx, config)
    if model_id is None:
        return None
    return build_session_start_msg(
        session_id,
        model_id,
        resolve_approval_mode(ctx, config),
        uuid7(),
        request_id,
        clear_developer_prompt=is_zero_canon(ctx),
    )


def unsupported_serve_flags(args: Iterable[str]) -> tuple[str, ...]:
    """Return ``--flag`` tokens in ``args`` that are not in the supported set."""
    return tuple(
        arg for arg in args
        if arg.startswith("--") and arg.split("=", 1)[0] not in SUPPORTED_MUSE_SERVE_FLAGS
    )
