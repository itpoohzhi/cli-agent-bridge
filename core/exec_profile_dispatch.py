"""Авторизация окончательного маршрута и однократное native-исполнение."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false

from collections.abc import Callable
from dataclasses import replace
from typing import Any

from core.exec_profile_capabilities import resolve_execution_owner, resolve_route_capabilities
from core.exec_profile_config import (
    is_server_loop_enabled,
    resolve_effective_cli_server_loop,
)
from core.exec_profile_cwd import CwdCheckInput, inspect_exec_cwd
from core.exec_profile_host import get_exec_service
from core.exec_profile_http import reject_exec_error
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_sessions import ExecBusyError, ExecTurnLease
from core.exec_profile_telemetry import get_exec_telemetry
from core.exec_profile_types import (
    ERR_EXEC_BUSY,
    ERR_EXEC_PROFILE_FORBIDDEN,
    BackendExecCapabilities,
    CwdFacts,
    ExecConfigSnapshot,
    ExecGrant,
    ExecPlan,
    ExecPolicyInput,
    ExecRequest,
)
from core.http_post_context import PostRequestContext
from core.http_post_routing import PostRoute


def _route_capabilities(
    route: PostRoute,
    adapter: Any,
    snap: ExecConfigSnapshot | None = None,
) -> BackendExecCapabilities | None:
    """Использует фактический транспорт, а не имя модели."""
    if isinstance(adapter, route.host.PassthroughAdapter):
        loop_on = is_server_loop_enabled()
        raw_kind = str(getattr(adapter, "kind", "") or "")
        if raw_kind == "gigachat_gopro_openai":
            return resolve_route_capabilities(
                "http_upstream", "gigachat_gopro_openai", server_loop_enabled=loop_on,
            )
        return resolve_route_capabilities("http_upstream", "http_upstream", server_loop_enabled=loop_on)
    kind = str(getattr(adapter, "kind", "unknown"))
    protocol = str(getattr(adapter, "_protocol", "") or "")
    v2_ok = True
    if kind == "stdio_resident" and protocol == "codex-app-server-v2":
        v2_ok = bool(adapter.preflight_check())
    cli_on, cli_transports = resolve_effective_cli_server_loop(snap)
    return resolve_route_capabilities(
        kind,
        protocol,
        stdio_v2_enabled=v2_ok,
        cli_server_loop_enabled=cli_on,
        cli_server_loop_transports=cli_transports,
    )


def _cwd_facts(request: ExecRequest, snap: ExecConfigSnapshot, grant: ExecGrant | None) -> CwdFacts | None:
    """Не проверяет cwd до установления grant, сохраняя порядок отказов."""
    if grant is None:
        return None
    effective = "ro" if request.autonomy == "off" or request.subagent_readonly else request.requested_profile
    return inspect_exec_cwd(CwdCheckInput(
        profile=effective or "ro",
        requested_cwd=request.requested_cwd,
        allowed_cwd_roots=grant.allowed_cwd_roots,
        sensitive_roots=snap.sensitive_roots,
        default_cwd=snap.default_cwd,
    ))


def authorize_route_execution(route: PostRoute, adapter: Any) -> tuple[ExecPlan | None, ExecTurnLease | None] | None:
    """Выдаёт lease только после единственного domain-решения для маршрута."""
    request: object = getattr(route.handler, "_exec_request", None)
    if not isinstance(request, ExecRequest) or request.requested_profile is None or request.review_profile_zc:
        return None, None
    # Отказ autonomy="high" ДО lookup гранта, preflight, cwd stat и аренды (OPEN-06).
    if request.autonomy == "high":
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "exec_profile_forbidden")
        return None
    service = get_exec_service(route.handler)
    if service is None or not service.is_enabled():
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "execution profile is disabled")
        return None
    token: str = route.host._extract_auth_token(route.handler)
    snap, principal, grant = service.resolve_principal_grant(token)
    del token
    decision = resolve_exec_plan(ExecPolicyInput(
        request=request, feature_enabled=snap.enabled, snapshot_valid=snap.valid,
        config_generation=snap.generation, principal_id=principal, grant=grant,
        capabilities=_route_capabilities(route, adapter, snap),
        cwd_facts=_cwd_facts(request, snap, grant),
    ))
    plan, rejection = decision.plan, decision.reject
    if rejection is not None:
        reject_exec_error(
            route.handler, rejection.http_status, rejection.code, rejection.reason,
            reason_detail=rejection.detail,
        )
        return None
    if plan is None:
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "execution plan is missing")
        return None
    plan = replace(
        plan,
        execution_owner=resolve_execution_owner(plan.capabilities),
        exec_protocol=plan.capabilities.protocol if plan.capabilities is not None else None,
    )
    try:
        lease = service.acquire_lease(plan)
    except ExecBusyError:
        get_exec_telemetry().inc("busy_503")
        reject_exec_error(route.handler, 503, ERR_EXEC_BUSY, "execution capacity is busy")
    except RuntimeError:
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "execution lease revoked")
    else:
        if plan.execution_owner == "SERVER_LOOP":
            get_exec_telemetry().inc("possible_effect")
        route.handler._exec_plan, route.handler._exec_lease = plan, lease
        return plan, lease
    return None


def _attach_scope_matches(route: PostRoute, turn_id: str, scope: str, *, allow_missing: bool = False) -> bool:
    """Не доверяет scope из тела и проверяет существующий серверный ход."""
    try:
        turn = route.host.TURN_MANAGER.get_turn(
            turn_id, owner_token_hash=route.host._owner_token_hash(route.handler),
        )
    except LookupError:
        return allow_missing
    except (ValueError, PermissionError):
        return False
    return getattr(turn, "exec_authorization_scope", None) == scope


def _unscoped_attach_allowed(route: PostRoute, ctx: dict[str, Any]) -> bool:
    """Не позволяет обычному запросу использовать зарегистрированный exec lease."""
    service = get_exec_service(route.handler)
    if service is None:
        return True
    turn_ids = (ctx.get("requested_turn_id"), ctx.get("resume_turn_id"))
    if any(lease_id in turn_ids for lease_id, _, _ in service.sessions.active_leases_snapshot()):
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "turn attach scope mismatch")
        return False
    return True


def apply_exec_plan_to_ctx(route: PostRoute, ctx: dict[str, Any], plan: ExecPlan | None) -> bool:
    """Заменяет клиентский cwd каноническим и закрывает чужое attach."""
    if plan is None:
        return _unscoped_attach_allowed(route, ctx)
    if plan.execution_mode != "server":
        return True
    ctx["cwd"] = plan.canonical_cwd or ""
    for key in ("requested_turn_id", "resume_turn_id"):
        turn_id = ctx.get(key)
        if turn_id and not _attach_scope_matches(
            route, turn_id, plan.authorization_scope, allow_missing=(key == "requested_turn_id"),
        ):
            reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "turn attach scope mismatch")
            return False
    ctx["exec_authorization_scope"] = plan.authorization_scope
    ctx["exec_effective_profile"] = plan.effective_profile
    return True


def bind_managed_execution(route: PostRoute, ctx: dict[str, Any]) -> bool:
    """Повторяет проверку после атомарного create/attach менеджера."""
    managed = ctx.get("managed_turn")
    if managed is None:
        return True
    scope: str | None = ctx.get("exec_authorization_scope") or None
    existing_scope: str | None = getattr(managed, "exec_authorization_scope", None) or None
    if ctx.get("attached_existing") and existing_scope != scope:
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "turn attach scope mismatch")
        return False
    if not ctx.get("attached_existing") and scope:
        managed.exec_authorization_scope = scope
    return True


def serve_native_with_exec(route: PostRoute, ctx: dict[str, Any], serve: Callable[[], None]) -> None:
    """После POSSIBLE_EFFECT не допускает retry или transport fallback."""
    lease: object = getattr(route.handler, "_exec_lease", None)
    if not isinstance(lease, ExecTurnLease):
        if ctx["attached_existing"]:
            serve()
        else:
            route.handler._serve_resilient(route.model["backend"], serve)
        return
    service = get_exec_service(route.handler)
    if service is None or not service.revalidate_lease(lease):
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "execution lease revoked")
        return
    if not lease.mark_possible_effect():
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "execution lease is not authorized")
        return
    try:
        serve()
    except BaseException:
        lease.mark_unknown()
        raise
    else:
        lease.mark_completed()


def release_route_execution(handler: Any) -> None:
    """Освобождает lease и cwd-lock даже после раннего отказа."""
    lease: object = getattr(handler, "_exec_lease", None)
    try:
        service = get_exec_service(handler)
        if isinstance(lease, ExecTurnLease) and service is not None:
            service.release_lease(lease)
    finally:
        handler._exec_lease = None
        handler._exec_plan = None


def execution_session_id(ctx: dict[str, Any]) -> Any:
    """Сохраняет старый session id без scope; execution получает свой namespace."""
    session_id = ctx["raw_key"] if ctx["keyed"] else ""
    scope = ctx.get("exec_authorization_scope")
    return f"{scope}:{session_id}" if scope else session_id


def finalize_route_execution(route: PostRoute, ctx: dict[str, Any]) -> None:
    """Освобождает lease даже при ошибке финализации managed turn."""
    try:
        managed = ctx.get("managed_turn")
        if managed is not None and not ctx["attached_existing"] and managed.is_active:
            route.host.TURN_MANAGER.finalize_abandoned_turn(managed)
    finally:
        release_route_execution(route.handler)


def cleanup_post_execution(context: PostRequestContext) -> None:
    """Сохраняет освобождение body/delivery при ошибке cleanup разрешения."""
    handler: Any = context.handler
    host: Any = context.host
    handler._active_managed_turn = None
    try:
        release_route_execution(handler)
    finally:
        try:
            context.release_body()
        finally:
            host._DELIVERY_BUDGET.release(handler._delivery_reserved)
            handler._delivery_reserved = 0
