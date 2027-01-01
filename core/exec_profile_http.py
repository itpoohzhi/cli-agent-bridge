"""Разбор execution wire и общий барьер chat до fallback alias."""

from __future__ import annotations

from collections.abc import Mapping
from http.client import HTTPMessage
from typing import Final, cast

from core import fallback_http_hook
from core.exec_profile_host import get_exec_service
from core.exec_profile_types import (
    ERR_EXEC_PROFILE_FORBIDDEN,
    ERR_EXEC_UNSUPPORTED,
    ERR_INVALID_EXEC_PROFILE,
    CwdReasonDetail,
    ExecRequest,
    parse_exec_profile_header,
)
from core.http_post_context import PostHandler, PostRequestContext
from core.subbridge_zero_canon import is_zero_canon_profile
from core.zc_tools_http_guard import guard_zc_tools_post
from core.zc_tools_request_policy import read_tools_facts
from core.zero_canon_http import (
    ZeroCanonHttpError,
    parse_review_profile_headers,
    parse_strict_review_profile,
)

_RESERVED_EXEC_FIELDS: Final = frozenset(
    {
        "exec_plan",
        "_exec_plan",
        "exec_lease",
        "_exec_lease",
        "exec_ticket",
        "_exec_ticket",
        "authorization_scope",
        "_exec_request",
        "grant_map",
        "exec_grants",
        "exec_config",
    }
)
_READONLY_ROLES: Final = frozenset(
    {
        "judge",
        "reviewer",
        "skeptic",
        "architect",
        "analyst",
    }
)
_READONLY_MULTI_PREFIXES: Final = (
    "answer-review",
    "panel-judge",
    "brief-review",
)


def _is_readonly_subagent(value: str) -> bool:
    """Распознаёт read-only роли и составные префиксы без обхода по первому токену."""
    normalized = value.strip().lower()
    if not normalized:
        return False
    if normalized.split("-", 1)[0] in _READONLY_ROLES:
        return True
    return any(
        normalized == prefix or normalized.startswith(prefix + "-")
        for prefix in _READONLY_MULTI_PREFIXES
    )


def reject_exec_error(
    handler: PostHandler,
    status: int,
    code: str,
    message: str,
    *,
    extra_headers: Mapping[str, str] | None = None,
    reason_detail: CwdReasonDetail | None = None,
) -> None:
    """Сохраняет identifier в обоих полях; reason_detail — только из закрытого перечня."""
    error: dict[str, str] = {"message": message, "type": code, "code": code}
    if reason_detail is not None:
        error["reason_detail"] = reason_detail
    payload = {"error": error}
    if extra_headers is None:
        handler._send(status, payload)  # pyright: ignore[reportPrivateUsage]
    else:
        handler._send(status, payload, extra_headers=dict(extra_headers))  # pyright: ignore[reportPrivateUsage]


def _header_values(
    headers: HTTPMessage | Mapping[str, str],
    name: str,
) -> tuple[str, ...]:
    """Сохраняет дубликаты и значения без нормализации execution-профиля."""
    if isinstance(headers, HTTPMessage):
        return tuple(headers.get_all(name) or ())
    return tuple(value for key, value in headers.items() if key.lower() == name.lower())


def _optional_text(value: object) -> str | None:
    """Нестроковое значение сохраняется как заведомо невалидная строка."""
    if value is None or isinstance(value, str):
        return value
    return ""


def build_exec_request(
    headers: HTTPMessage | Mapping[str, str],
    request: Mapping[str, object],
    *,
    review_profile_zc: bool,
) -> ExecRequest:
    """Разбирает wire один раз в неизменяемые факты без IO и решения policy."""
    raw_values = _header_values(headers, "X-Exec-Profile")
    requested, invalid = parse_exec_profile_header(raw_values)
    subagents = _header_values(headers, "X-Subagent-Id")
    subagent = subagents[0] if subagents else None
    readonly = any(_is_readonly_subagent(value) for value in subagents)
    extra: object = request.get("extra_body")
    nested: Mapping[str, object] = (
        cast(Mapping[str, object], extra) if isinstance(extra, dict) else {}
    )
    facts = read_tools_facts(request, headers=tuple(headers.items()))
    return ExecRequest(
        requested_profile=requested,
        header_raw_values=raw_values,
        header_invalid=invalid,
        review_profile_zc=review_profile_zc,
        requested_cwd=_optional_text(nested.get("cwd")),
        autonomy=_optional_text(request.get("autonomy")),
        subagent_id=subagent,
        subagent_readonly=readonly,
        has_client_tools=(
            facts.active
            or request.get("agent_tools") is True
            or request.get("emulate_tools") is True
        ),
        has_reserved_fields=bool(_RESERVED_EXEC_FIELDS.intersection(request)),
        zc_facts=facts if review_profile_zc else None,
    )


def _validate_review_profile(context: PostRequestContext) -> str | None:
    """Строго валидирует X-Review-Profile до выбора fallback alias."""
    handler = context.handler
    try:
        profile = parse_strict_review_profile(
            parse_review_profile_headers(handler.headers),
        )
    except ZeroCanonHttpError as exc:
        handler._reject(exc.status_code, exc.code, str(exc))  # pyright: ignore[reportPrivateUsage]
        return None
    setattr(handler, "_review_profile", profile)
    return profile


def _admit_explicit(context: PostRequestContext, request: ExecRequest) -> bool:
    """Проверяет доступность execution до alias, не выдавая разрешение на запуск."""
    handler = context.handler
    if request.has_reserved_fields:
        reject_exec_error(
            handler, 400, ERR_INVALID_EXEC_PROFILE, "reserved execution fields"
        )
        return False
    service = get_exec_service(handler)
    if service is None or not service.is_enabled():
        reject_exec_error(
            handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "execution profile is disabled"
        )
        return False
    snapshot = service.load_snapshot()
    if not snapshot.valid or not snapshot.enabled:
        reject_exec_error(
            handler,
            403,
            ERR_EXEC_PROFILE_FORBIDDEN,
            "execution configuration is unavailable",
        )
        return False
    if fallback_http_hook.is_alias_request(context.request):
        reject_exec_error(
            handler,
            400,
            ERR_EXEC_UNSUPPORTED,
            "fallback alias does not support X-Exec-Profile",
        )
        return False
    return True


def admit_chat_ingress(context: PostRequestContext) -> bool:
    """Применяет безусловный ZC guard и сохраняет серверные факты до alias."""
    profile = _validate_review_profile(context)
    if profile is None:
        return False
    zero_canon = is_zero_canon_profile(profile)
    if zero_canon and not guard_zc_tools_post(context):
        return False
    request = build_exec_request(
        context.handler.headers,
        context.request,
        review_profile_zc=zero_canon,
    )
    setattr(context.handler, "_exec_request", request)
    if zero_canon:
        return True
    if request.header_invalid:
        reject_exec_error(
            context.handler,
            400,
            ERR_INVALID_EXEC_PROFILE,
            "invalid X-Exec-Profile",
        )
        return False
    if request.requested_profile is None:
        return True
    return _admit_explicit(context, request)
