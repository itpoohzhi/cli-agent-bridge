"""Чистое решение о профиле исполнения без доступа к окружению и IO."""

from __future__ import annotations

import hashlib

from core.exec_profile_types import (
    ALLOWED_EXEC_PROFILES,
    ERR_CWD_OUTSIDE_ROOTS,
    ERR_EXEC_CWD_REQUIRED,
    ERR_EXEC_PROFILE_FORBIDDEN,
    ERR_EXEC_TOOLS_CONFLICT,
    ERR_EXEC_UNSUPPORTED,
    ERR_INVALID_EXEC_CWD,
    ERR_INVALID_EXEC_PROFILE,
    ERR_SENSITIVE_CWD,
    CwdReasonDetail,
    ExecDecision,
    ExecPlan,
    ExecPolicyInput,
    ExecReject,
)
from core.zc_tools_request_policy import (
    ZC_CAPABILITY_FORBIDDEN_CODE,
    ToolsFacts,
    decide_zc_tools,
)


def _deny(
    code: str,
    status: int = 400,
    *,
    detail: CwdReasonDetail | None = None,
) -> ExecDecision:
    return ExecDecision(None, ExecReject(status, code, code, detail=detail))


def _zero_canon_facts(inp: ExecPolicyInput) -> ToolsFacts:
    """Объединяет факты без ослабления любого признака активности."""
    request = inp.request
    facts = request.zc_facts or ToolsFacts(
        False,
        False,
        "absent",
        False,
        False,
        "absent",
    )
    return ToolsFacts(
        tools_declared=facts.tools_declared,
        tools_invalid=facts.tools_invalid or request.has_client_tools,
        tool_choice=facts.tool_choice,
        functions_declared=facts.functions_declared,
        functions_invalid=facts.functions_invalid,
        function_call=facts.function_call,
        present_keys=facts.present_keys,
        capability_forbidden=(
            facts.capability_forbidden
            or request.autonomy not in (None, "off")
            or request.has_reserved_fields
        ),
        exec_profile_header_present=(
            facts.exec_profile_header_present
            or bool(request.header_raw_values)
            or request.requested_profile is not None
            or request.header_invalid
        ),
        capability_keys=facts.capability_keys,
        strip_extra_body_keys=facts.strip_extra_body_keys,
    )


def _resolve_zero_canon(inp: ExecPolicyInput) -> ExecDecision:
    request = inp.request
    facts = _zero_canon_facts(inp)
    decision = decide_zc_tools(True, facts)
    if not decision.allow:
        return ExecDecision(
            None,
            ExecReject(
                400,
                decision.code or ZC_CAPABILITY_FORBIDDEN_CODE,
                decision.reason,
            ),
        )
    if (
        request.header_raw_values
        or request.header_invalid
        or request.requested_profile is not None
    ):
        return _deny(ZC_CAPABILITY_FORBIDDEN_CODE)
    plan = ExecPlan(
        requested_profile=None,
        effective_profile="zero-canon",
        execution_mode="toolless",
        canonical_cwd=None,
        capabilities=None,
        authorization_scope="",
        grant_id=None,
        config_generation=0,
        strip_keys=decision.strip_keys,
        strip_extra_body_keys=decision.strip_extra_body_keys,
    )
    return ExecDecision(plan, None)


def _legacy_plan() -> ExecDecision:
    return ExecDecision(
        ExecPlan(
            requested_profile=None,
            effective_profile="standard",
            execution_mode="legacy",
            canonical_cwd=None,
            capabilities=None,
            authorization_scope="",
            grant_id=None,
            config_generation=0,
            allow_warm_reuse=True,
        ),
        None,
    )


def _effective_profile(inp: ExecPolicyInput) -> str:
    if inp.request.autonomy == "off" or inp.request.subagent_readonly:
        return "ro"
    return inp.request.requested_profile or "ro"


def _check_backend(inp: ExecPolicyInput, effective: str) -> ExecDecision | None:
    caps = inp.capabilities
    if (
        caps is None
        or not caps.supports_server_native
        or effective not in caps.supported_profiles
        or not caps.translator_id
    ):
        return _deny(ERR_EXEC_UNSUPPORTED)
    return None


def _check_cwd(inp: ExecPolicyInput, effective: str) -> ExecDecision | None:
    facts = inp.cwd_facts
    if effective == "coder" and (facts is None or not facts.provided):
        return _deny(ERR_EXEC_CWD_REQUIRED)
    if facts is None:
        return _deny(ERR_INVALID_EXEC_CWD)
    if facts.is_sensitive:
        return _deny(ERR_SENSITIVE_CWD)
    if not facts.valid:
        code = facts.error_code or ERR_INVALID_EXEC_CWD
        detail: CwdReasonDetail | None = (
            (facts.reason_detail or "io_denied") if code == ERR_CWD_OUTSIDE_ROOTS else None
        )
        return _deny(code, detail=detail)
    return _check_cwd_location(inp, effective)


def _check_cwd_location(inp: ExecPolicyInput, effective: str) -> ExecDecision | None:
    facts = inp.cwd_facts
    if facts is None:
        return _deny(ERR_INVALID_EXEC_CWD)
    if facts.canonical_cwd is None or not facts.canonical_cwd:
        return _deny(ERR_INVALID_EXEC_CWD)
    if (
        (effective in ("coder", "ro") or (inp.grant is not None and bool(inp.grant.allowed_cwd_roots)))
        and facts.provided
        and not facts.inside_allowed_roots
    ):
        return _deny(ERR_CWD_OUTSIDE_ROOTS, detail=facts.reason_detail or "not_in_granted_roots")
    return None


def build_authorization_scope(inp: ExecPolicyInput, effective_profile: str) -> str:
    """Версионированный digest с однозначным разделением полей по длине."""
    fields = (
        inp.principal_id,
        inp.grant.grant_id if inp.grant else None,
        str(inp.config_generation),
        inp.request.requested_profile,
        effective_profile,
        inp.cwd_facts.canonical_cwd if inp.cwd_facts else None,
        "server",
        inp.capabilities.capability_fingerprint if inp.capabilities else None,
    )
    digest = hashlib.sha256(b"exec-authorization-scope:v1:")
    for value in fields:
        encoded = value.encode("utf-8") if value is not None else b""
        marker = b"n" if value is None else b"s"
        digest.update(marker + str(len(encoded)).encode("ascii") + b":" + encoded)
    return "v1:" + digest.hexdigest()


def _server_plan(inp: ExecPolicyInput, effective: str) -> ExecDecision:
    plan = ExecPlan(
        requested_profile=inp.request.requested_profile,
        effective_profile=effective,
        execution_mode="server",
        canonical_cwd=inp.cwd_facts.canonical_cwd if inp.cwd_facts else None,
        capabilities=inp.capabilities,
        authorization_scope=build_authorization_scope(inp, effective),
        grant_id=inp.grant.grant_id if inp.grant else None,
        config_generation=inp.config_generation,
        allow_warm_reuse=False,
        requires_cwd_lock=effective in ("coder", "direct-full"),
    )
    return ExecDecision(plan, None)


def resolve_exec_plan(inp: ExecPolicyInput) -> ExecDecision:
    """Единственная точка решения; проверяет факты в порядке границ доверия."""
    request = inp.request
    if request.review_profile_zc:
        return _resolve_zero_canon(inp)
    if request.header_invalid:
        return _deny(ERR_INVALID_EXEC_PROFILE)
    if request.requested_profile is None:
        return _legacy_plan()
    return _resolve_explicit(inp)


def _check_authorization(inp: ExecPolicyInput) -> ExecDecision | None:
    request = inp.request
    # Безусловный запрет autonomy="high" до проверки гранта, аренды и спавна (OPEN-06).
    if request.autonomy == "high":
        return _deny(ERR_EXEC_PROFILE_FORBIDDEN, 403)
    if request.requested_profile not in ALLOWED_EXEC_PROFILES:
        return _deny(ERR_INVALID_EXEC_PROFILE)
    if not inp.feature_enabled or not inp.snapshot_valid:
        return _deny(ERR_EXEC_PROFILE_FORBIDDEN, 403)
    if request.has_reserved_fields:
        return _deny(ERR_INVALID_EXEC_PROFILE)
    if (
        inp.grant is None
        or not inp.principal_id
        or request.requested_profile not in inp.grant.allowed_profiles
    ):
        return _deny(ERR_EXEC_PROFILE_FORBIDDEN, 403)
    return None


def _resolve_explicit(inp: ExecPolicyInput) -> ExecDecision:
    rejection = _check_authorization(inp)
    if rejection is not None:
        return rejection
    effective = _effective_profile(inp)
    if inp.request.has_client_tools:
        return _deny(ERR_EXEC_TOOLS_CONFLICT)
    rejection = _check_backend(inp, effective)
    if rejection is not None:
        return rejection
    rejection = _check_cwd(inp, effective)
    if rejection is not None:
        return rejection
    return _server_plan(inp, effective)
