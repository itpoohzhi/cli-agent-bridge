"""Thin HTTP adapter enforcing the Zero-Canon tools barrier."""

from __future__ import annotations

import json
from typing import Any, Final

from core.http_post_context import PostRequestContext
from core.subbridge_zero_canon import is_zero_canon_profile
from core.zc_tools_request_policy import (
    ZC_TOOLS_FORBIDDEN_CODE,
    decide_zc_tools,
    read_tools_facts,
    sanitize_toolless_payload,
)

ZC_REJECT_HEADERS: Final[dict[str, str]] = {
    "X-Review-Profile": "Zero-Canon",
    "X-ZC-Barrier": "request",
    "Cache-Control": "no-store",
}


def guard_zc_tools_post(context: PostRequestContext) -> bool:
    """Reject active tools before routing; strip toolless leftovers."""
    profile: Any = getattr(context.handler, "_review_profile", None)
    if not is_zero_canon_profile(profile):
        return True
    raw_req = context.request
    facts = read_tools_facts(raw_req)
    decision = decide_zc_tools(True, facts, raw_req)
    if not decision.allow:
        context.handler._reject(
            400,
            decision.code or ZC_TOOLS_FORBIDDEN_CODE,
            decision.reason,
            model=str(raw_req.get("model") or "unknown"),
            extra_headers=dict(ZC_REJECT_HEADERS),
        )
        return False
    if decision.strip_keys:
        cleaned = sanitize_toolless_payload(raw_req, decision.strip_keys)
        body = json.dumps(cleaned, ensure_ascii=False).encode("utf-8")
        context.prepare_route(body, cleaned)
    return True
