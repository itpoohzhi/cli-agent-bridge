"""Тонкий HTTP-адаптер барьера инструментов Zero-Canon."""

from __future__ import annotations

import json
from collections.abc import Mapping
from http.client import HTTPMessage
from types import MappingProxyType
from typing import Final, cast

from core.http_post_context import PostRequestContext
from core.subbridge_zero_canon import is_zero_canon_profile
from core.zc_tools_request_policy import (
    ZC_TOOLS_FORBIDDEN_CODE,
    decide_zc_tools,
    read_tools_facts,
    sanitize_toolless_payload,
)

ZC_REJECT_HEADERS: Final = MappingProxyType(
    {
        "X-Review-Profile": "Zero-Canon",
        "X-ZC-Barrier": "request",
        "Cache-Control": "no-store",
    }
)


def guard_zc_tools_post(context: PostRequestContext) -> bool:
    """Отклоняет возможности до маршрутизации и очищает остатки запроса."""
    profile: object = getattr(context.handler, "_review_profile", None)
    if not isinstance(profile, str) or not is_zero_canon_profile(profile):
        return True
    raw_req = context.request
    headers = cast(
        Mapping[str, str] | HTTPMessage | None,
        getattr(context.handler, "headers", None),
    )
    facts = read_tools_facts(
        raw_req,
        headers=list(headers.items()) if headers is not None else None,
    )
    decision = decide_zc_tools(True, facts, raw_req)
    if not decision.allow:
        context.handler._reject(  # pyright: ignore[reportPrivateUsage]
            400,
            decision.code or ZC_TOOLS_FORBIDDEN_CODE,
            decision.reason,
            model=str(raw_req.get("model") or "unknown"),
            extra_headers=dict(ZC_REJECT_HEADERS),
        )
        return False
    if decision.strip_keys or decision.strip_extra_body_keys:
        cleaned = sanitize_toolless_payload(
            raw_req,
            decision.strip_keys,
            decision.strip_extra_body_keys,
        )
        body = json.dumps(cleaned, ensure_ascii=False).encode("utf-8")
        context.prepare_route(body, cleaned)
        context.handler._parsed_req = cleaned  # pyright: ignore[reportPrivateUsage]
    return True
