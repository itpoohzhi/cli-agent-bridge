from __future__ import annotations

# Чистая сборка тела и заголовков loopback Zero-Canon proxy (allowlist, stream по запросу).

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from core.chat_key import SRC_HEADER_CHAT_ID, resolve_chat_key  # pyright: ignore[reportUnknownVariableType]
from core.native_turn_context import NativeTurnPayload, get_current_native_payload
from core.request_id import (
    HEADER as REQUEST_ID_HEADER,
    current_request_id,
    generate as generate_request_id,
)
from core.subbridge_zero_canon import REVIEW_PROFILE_HEADER, ZERO_CANON_PROFILE, is_zero_canon_profile
from core.wave2_flags import FLAG_REQUEST_ID_V2, resolved_mode

CHAT_ID_HEADER = "X-DSH-Chat-Id"
_PASS_HEADERS = {"x-subagent-id": "X-Subagent-Id", "authorization": "Authorization"}
_BRIDGE_KEY_ENVS = ("CLAUDE_P_BRIDGE_KEY", "CLAUDE_BRIDGE_KEY")


@dataclass(frozen=True)
class BridgeProxyOptions:
    """Опции сборки тела proxy-запроса."""

    reasoning_effort: str | None = None
    chat_id: str | None = None
    prompt_cache_key: str | None = None
    native_payload: NativeTurnPayload | None = None


def _clean_effort(value: object) -> str | None:
    """Непустая строка после strip, иначе None."""
    return (value.strip() or None) if isinstance(value, str) else None


def _effective_effort(options: BridgeProxyOptions, native: NativeTurnPayload) -> str | None:
    """Effort: options > native.reasoning_effort > native.reasoning['effort']; только непустые str."""
    reasoning: object = getattr(native, "reasoning", None)
    is_map = isinstance(reasoning, Mapping)
    nested: object = cast(Mapping[str, object], reasoning).get("effort") if is_map else None
    for raw in (options.reasoning_effort, getattr(native, "reasoning_effort", None), nested):
        found = _clean_effort(raw)
        if found:
            return found
    return None


def _optional_fields(options: BridgeProxyOptions) -> dict[str, object]:
    native = options.native_payload if options.native_payload else NativeTurnPayload()
    candidates: dict[str, object] = {
        "prompt_cache_key": options.prompt_cache_key if options.prompt_cache_key else native.prompt_cache_key,
        "reasoning_effort": _effective_effort(options, native),
        "tools": native.to_tools_list(),
        "tool_choice": native.to_tool_choice(),
        "stream_options": native.to_stream_options(),
    }
    return {k: v for k, v in candidates.items() if bool(v)}


def build_bridge_proxy_body(
    model: str,
    prompt: str,
    options: BridgeProxyOptions | None = None,
    *,
    stream: bool = False,
) -> dict[str, object]:
    """Тело `/chat/completions`: allowlist полей; `stream=False` по умолчанию (обратная совместимость)."""
    opts = options if options else BridgeProxyOptions()
    native = opts.native_payload
    messages = native.to_messages_list() if native else []
    rendered = messages if messages else [{"role": "user", "content": prompt}]
    body = {
        "model": model,
        "messages": rendered,
        "stream": bool(stream),
        **_optional_fields(opts),
    }
    if stream:
        existing = body.get("stream_options")
        stream_options = dict(cast(dict[str, object], existing)) if isinstance(existing, dict) else {}
        stream_options["include_usage"] = True
        body["stream_options"] = stream_options
    return body


def _valid_chat_id(chat_id: str | None) -> str | None:
    raw = chat_id if chat_id else ""
    key = resolve_chat_key({}, {SRC_HEADER_CHAT_ID: raw}, sources=(SRC_HEADER_CHAT_ID,))
    val = key.value if key.keyed else None
    return val


def _maybe_set_request_id(out: dict[str, str]) -> None:
    rid_mode = resolved_mode(FLAG_REQUEST_ID_V2)
    if rid_mode != "enforce":
        return
    rid = current_request_id.get(None) or generate_request_id("enforce")
    out[REQUEST_ID_HEADER] = rid


def build_bridge_proxy_headers(
    base_headers: Mapping[str, str] | None, *, chat_id: str | None = None
) -> dict[str, str]:
    """Allowlist заголовков; невалидный/пустой `chat_id` — fail-open (без заголовка)."""
    out = {
        "Content-Type": "application/json",
        REVIEW_PROFILE_HEADER: ZERO_CANON_PROFILE,
    }
    hdrs = base_headers if base_headers else {}
    for name, value in hdrs.items():
        target = _PASS_HEADERS.get(name.lower())
        if target and value:
            out[target] = value
    env_key = next((v for n in _BRIDGE_KEY_ENVS if (v := os.environ.get(n))), "")
    if env_key:
        out["Authorization"] = f"Bearer {env_key}"
    valid = _valid_chat_id(chat_id)
    if valid:
        out[CHAT_ID_HEADER] = valid
    _maybe_set_request_id(out)
    return out


def sanitize_zc_native_payload(raw_native: NativeTurnPayload) -> NativeTurnPayload:
    """Копирует текстовый контекст по allowlist, отсекая tools и session extras."""
    # Пересобираем базовый DTO: extra_body (session_id/resume/fork_session) и состояние сабкласса
    # не должны пересекать границу Zero-Canon.
    return NativeTurnPayload(
        messages=tuple(raw_native.to_messages_list()),
        tools=(),
        tool_choice=None,
        prompt_cache_key=raw_native.prompt_cache_key,
        stream_options=raw_native.to_stream_options(),
    )


def _zc_proxy_effort(ctx: object) -> str | None:
    raw_eff = str(getattr(ctx, "effort", "") or "").strip()
    return raw_eff if raw_eff and raw_eff.lower() != "default" else None


def build_toolless_zc_proxy_options(ctx: object, profile: str) -> BridgeProxyOptions | None:
    """Собирает опции toolless Zero-Canon с сохранением ролей native messages."""
    if not is_zero_canon_profile(profile):
        return None
    effort = _zc_proxy_effort(ctx)
    ephemeral = bool(getattr(ctx, "conversation_ephemeral", True))
    conv_id = str(getattr(ctx, "conversation_id", "") or "").strip()
    chat_id = conv_id if (not ephemeral and conv_id) else None
    cache_key = str(getattr(ctx, "cache_key", "") or "").strip() or None
    raw_native = getattr(ctx, "native_payload", None) or get_current_native_payload()
    native = sanitize_zc_native_payload(raw_native) if raw_native is not None else None
    return BridgeProxyOptions(
        reasoning_effort=effort, chat_id=chat_id, prompt_cache_key=cache_key, native_payload=native
    )
