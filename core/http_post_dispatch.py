"""Исполнение разрешённого POST через поздно связанные порты host."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false

import inspect
import math
import os
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from itertools import count
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any, cast

from core import first_progress_policy as _first_progress_policy
from core import manifest_dialect_dispatch as _mdd
from core.attachment_contract import AttachmentError, settings_from_mapping
from core.delivery_methods import (DOCUMENT_BLOCK_TYPES, RESIDENT_INLINE_METHODS, attachment_route_kind,
                                   attachment_set_scope, get_active_attachment_set,
                                   has_attachments, resolve_document_mode, strip_attachment_payloads)
from core.exec_loop_facade import dispatch_passthrough_entry
from core.exec_profile_dispatch import (
    apply_exec_plan_to_ctx, authorize_route_execution, bind_managed_execution,
    cleanup_post_execution, execution_session_id, finalize_route_execution, serve_native_with_exec,
)
from core.first_progress_header import (
    InvalidFirstProgressHeaderError,
    parse_first_progress_header,
)
from core.first_progress_policy import (
    FirstProgressSnapshot,
    bind_first_progress_snapshot,
    is_header_feature_enabled,
)
from core.http_post_context import PostRequestContext
from core.http_post_ingress import begin_post, read_post_request
from core.http_post_routing import (
    PostRoute, PreparedPostBody, log_route, native_autonomy, native_effort,
    prepare_post_body, prepare_route_request, resolve_post_route, selected_route_allowed,
)
from core.ingress_surrogate_guard import guard_route_payload, safe_transcribe
from core.muse_budget_breaker import muse_inflight_scope, reject_muse_inflight
from core.native_turn_context import build_native_turn_payload, native_payload_scope
from core.param_adapter import ThinkingBudgetConfigError
from core.resident_identity import turn_ids_and_resident_ctx
from core.turn_dispatch import active_attempt_route_key, active_attempt_sizing
from core.wave1_contract_hook import observe_post_contract

# Служебные ключи ExecPlan читаются только до _serve_native и не должны попадать в ход.
_NATIVE_SCRATCH = frozenset(
    {
        "requested_turn_id",
        "resume_turn_id",
        "messages",
        "raw_key",
        "keyed",
        "exec_authorization_scope",
        "exec_effective_profile",
    }
)

_SNAPSHOT_KEY = "first_progress_snapshot"
_REVISION_ENV = "BRIDGE_FIRST_PROGRESS_POLICY_REVISION"
_MAX_REVISION_DRAIN_S = 900.0


class _RejectedFirstProgressHeader(Exception):
    """Внутренний маркер уже отправленного HTTP-отказа."""


@dataclass(slots=True)
class _RevisionLease:
    revision: str
    drain_bound_s: float
    drain_deadline: float | None = None


_REVISION_LOCK = Lock()
_REVISION_IDS = count()
_REVISION_LEASES: dict[int, _RevisionLease] = {}
_revision_release_count = 0


def _current_policy_revision() -> str:
    return os.environ.get(_REVISION_ENV, "v1")


def revision_drain_bound_s(safety_cap_s: float) -> float:
    """Максимальное время хранения lease старой ревизии."""
    if not math.isfinite(safety_cap_s) or safety_cap_s <= 0.0:
        return 0.0
    return min(safety_cap_s, _MAX_REVISION_DRAIN_S)


def _sweep_revision_leases(current_revision: str, now: float) -> None:
    """Вызывается под _REVISION_LOCK; не изменяет бюджет исполняемого turn."""
    global _revision_release_count

    expired: list[int] = []
    for lease_id, lease in _REVISION_LEASES.items():
        if lease.revision == current_revision:
            continue
        if lease.drain_deadline is None:
            lease.drain_deadline = now + lease.drain_bound_s
        if now >= lease.drain_deadline:
            expired.append(lease_id)
    for lease_id in expired:
        del _REVISION_LEASES[lease_id]
        _revision_release_count += 1


def active_old_revision_count() -> int:
    """Число ещё удерживаемых leases старых ревизий после bounded drain."""
    revision = _current_policy_revision()
    with _REVISION_LOCK:
        _sweep_revision_leases(revision, monotonic())
        return sum(
            lease.revision != revision for lease in _REVISION_LEASES.values()
        )


def lease_release_count() -> int:
    """Число освобождённых leases, включая истёкшие leases старых ревизий."""
    with _REVISION_LOCK:
        _sweep_revision_leases(_current_policy_revision(), monotonic())
        return _revision_release_count


@contextmanager
def _first_progress_lease(snapshot: FirstProgressSnapshot) -> Iterator[None]:
    """Удерживает только учётную lease на время синхронного serve."""
    global _revision_release_count

    lease_id = next(_REVISION_IDS)
    with _REVISION_LOCK:
        _REVISION_LEASES[lease_id] = _RevisionLease(
            revision=snapshot.policy_revision,
            drain_bound_s=revision_drain_bound_s(snapshot.baseline_safety_cap_s),
        )
        _sweep_revision_leases(_current_policy_revision(), monotonic())
    try:
        yield
    finally:
        with _REVISION_LOCK:
            if _REVISION_LEASES.pop(lease_id, None) is not None:
                _revision_release_count += 1
            _sweep_revision_leases(_current_policy_revision(), monotonic())


def _deadline_inputs_for_route(route: PostRoute) -> Any:
    """Создаёт inputs через публичный конструктор, используемый policy.

    Policy владеет импортом DeadlineInputs. Здесь поддерживаются названия
    timeout-полей разных ревизий контракта без импорта третьего core-модуля.
    Остальные необязательные поля сохраняют значения конструктора.
    """
    handler = route.handler
    safety_cap_s = float(handler._effective_safety_cap_s())
    idle_s = float(handler._effective_idle_timeout_s())
    first_event_getter = getattr(handler, "_effective_first_event_timeout_s", None)
    if not callable(first_event_getter):
        first_event_getter = getattr(handler, "_effective_first_event_s", None)
    first_event_value = (
        first_event_getter() if callable(first_event_getter) else None
    )
    first_event_s = (
        float(first_event_value)
        if isinstance(first_event_value, (int, float, str))
        and not isinstance(first_event_value, bool)
        else idle_s
    )

    constructor: Any = getattr(_first_progress_policy, "DeadlineInputs")
    values: dict[str, Any] = {}
    positional: list[Any] = []
    for name, parameter in inspect.signature(constructor).parameters.items():
        if parameter.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        value: Any
        if name in {"environ", "env"}:
            value = os.environ
        elif "first_event" in name or "first_progress" in name:
            value = first_event_s
        elif "idle" in name and name.endswith("_s"):
            value = idle_s
        elif "safety_cap" in name:
            value = safety_cap_s
        elif parameter.default is not inspect.Parameter.empty:
            if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
                positional.append(parameter.default)
            continue
        else:
            raise TypeError(f"unsupported DeadlineInputs field: {name}")
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            positional.append(value)
        else:
            values[name] = value
    return constructor(*positional, **values)


def _resolve_first_progress_snapshot(
    route: PostRoute,
) -> FirstProgressSnapshot | None:
    if not is_header_feature_enabled():
        return None

    headers = getattr(route.handler, "headers", None)
    raw_items = tuple(headers.items()) if headers is not None else ()
    # Absent headers retain the baseline without constructing policy inputs.
    # Parsing without a cap first also rejects malformed input before binding.
    try:
        preliminary = parse_first_progress_header(raw_items)
    except InvalidFirstProgressHeaderError:
        _ = route.reject(
            400,
            "invalid_request",
            "invalid X-Bridge-First-Progress-Timeout-S",
        )
        raise _RejectedFirstProgressHeader from None
    if not preliminary.present:
        return None

    inputs = _deadline_inputs_for_route(route)
    total_budget_s = float(route.handler._effective_safety_cap_s())
    baseline = bind_first_progress_snapshot(
        inputs,
        header_override_s=None,
        enabled=True,
        total_budget_s=total_budget_s,
        policy_revision=_current_policy_revision(),
    )
    safety_cap = baseline.baseline_safety_cap_s
    try:
        parsed = parse_first_progress_header(
            raw_items,
            resolved_safety_cap_s=safety_cap,
        )
    except InvalidFirstProgressHeaderError:
        _ = route.reject(
            400,
            "invalid_request",
            "invalid X-Bridge-First-Progress-Timeout-S",
        )
        raise _RejectedFirstProgressHeader from None

    return bind_first_progress_snapshot(
        inputs,
        header_override_s=parsed.value_s,
        enabled=True,
        total_budget_s=total_budget_s,
        policy_revision=baseline.policy_revision,
    )


def _strip_first_progress_spoof(route: PostRoute) -> None:
    """Удаляет внутреннее поле из обоих поддерживаемых уровней body."""
    request = route.request
    extra = request.get("extra_body")
    has_extra_spoof = isinstance(extra, dict) and _SNAPSHOT_KEY in extra
    if _SNAPSHOT_KEY not in request and not has_extra_spoof:
        return
    cleaned = dict(request)
    _ = cleaned.pop(_SNAPSHOT_KEY, None)
    if isinstance(extra, dict) and has_extra_spoof:
        clean_extra = dict(cast(dict[str, Any], extra))
        _ = clean_extra.pop(_SNAPSHOT_KEY, None)
        cleaned["extra_body"] = clean_extra
    route.request = cleaned


def _apply_passthrough_transforms(
    prepared: dict[str, Any],
    route: PostRoute,
    body: PreparedPostBody,
    adapter: Any,
) -> dict[str, Any]:
    return _mdd.apply_passthrough_transforms(prepared, route, body, adapter)


def _passthrough(
    route: PostRoute,
    adapter: Any,
    body: PreparedPostBody | None,
) -> None:
    host, handler = route.host, route.handler
    if host.passthrough_autonomy_validation_enabled(True):
        try:
            host.validate_autonomy_request(route.request.get("autonomy"))
        except host.AutonomyViolation as error:
            _ = route.reject(400, error.reason, str(error))
            return
    if route.raw_model != route.model_id and route.alias is None:
        handler._reject(
            400, "model_not_allowed", "passthrough requires an exact model id"
        )
        return
    body = body if body is not None else prepare_post_body(route)
    sizing = getattr(route, "sizing_decision", None)
    try:
        if host.flag_enabled("BRIDGE_TRANSPORT_ROUTING_ENABLED"):
            prepared = prepare_route_request(
                dict(body.request), route.model, route.model_id, route.alias_effort, sizing_decision=sizing
            )
        else:
            prepared = _prepare_legacy_passthrough(route, body)
        prepared = _apply_passthrough_transforms(prepared, route, body, adapter)
        messages = prepared.get("messages")
        if isinstance(messages, list) and resolve_document_mode(route.model, host.FLEET) is None:
            clean = strip_attachment_payloads(messages, types=DOCUMENT_BLOCK_TYPES)
            if clean != messages:
                prepared = dict(prepared, messages=clean)
    except host.EffortValidationError as exc:
        _ = route.reject(400, "unsupported_reasoning_effort", str(exc))
        return
    except ThinkingBudgetConfigError as exc:
        _ = route.reject(400, "invalid_request", str(exc))
        return
    except _mdd.ParamDegradedError as exc:
        _mdd.handle_param_degraded(route, exc)
        return
    raw = (
        body.raw
        if prepared == body.request
        else host.json.dumps(prepared, ensure_ascii=False).encode("utf-8")
    )
    req_eff = body.request.get("reasoning_effort")
    eff_eff = prepared.get("reasoning_effort")
    effort_clamp: tuple[str, str] | None = None
    if (
        isinstance(req_eff, str)
        and isinstance(eff_eff, str)
        and req_eff.strip().lower() != eff_eff.strip().lower()
    ):
        req_clean = req_eff.strip().lower()
        eff_clean = eff_eff.strip().lower()
        if (
            req_clean
            and eff_clean
            and req_clean.isascii()
            and eff_clean.isascii()
            and all(ch.isalnum() or ch in "_-" for ch in req_clean)
            and all(ch.isalnum() or ch in "_-" for ch in eff_clean)
        ):
            effort_clamp = (req_clean, eff_clean)
    log_route(route, "passthrough")
    serve_kwargs: dict[str, Any] = {"_hub_auth_ok": route.ingress.hub_auth_ok}
    if effort_clamp is not None:
        serve_kwargs["_effort_clamp"] = effort_clamp
    tok = active_attempt_sizing.set(sizing) if sizing is not None else None
    rtok = active_attempt_route_key.set((str(route.model.get("backend") or ""), route.model_id)) if sizing is not None else None
    try:
        handler._serve_resilient(
            route.model["backend"],
            partial(handler._serve_passthrough, adapter, raw, prepared, route.model_id, **serve_kwargs),
        )
    finally:
        if rtok is not None:
            active_attempt_route_key.reset(rtok)
        if tok is not None:
            active_attempt_sizing.reset(tok)


def _prepare_legacy_passthrough(
    route: PostRoute, body: PreparedPostBody
) -> dict[str, Any]:
    host = route.host
    opts = host.PassthroughOptions(
        alias=route.alias,
        alias_effort=route.alias_effort,
        effort_on=host.flag_enabled(host.FLAG_EFFORT_CATALOG),
    )
    prepared, effort = host.prepare_passthrough_request(
        dict(body.request), route.model, route.model_id, opts
    )
    if effort.clamped_from is not None:
        host._log(
            host.describe_clamp(
                "passthrough reasoning_effort",
                effort.clamped_from,
                effort.value,
                route.model_id,
                host._LOG_EFFORT_MAX,
            )
        )
    return prepared


def _native_parameters(route: PostRoute) -> dict[str, Any] | None:
    effort = native_effort(route)
    if effort is None:
        return None
    autonomy = native_autonomy(route)
    if autonomy is None:
        return None
    if route.request.get("reasoning") is not None:
        _ = route.reject(
            400, "unsupported_parameter", "reasoning parameter is not supported"
        )
        return None
    return {
        "model": route.model_id,
        "target_model": route.host.resolve_target_model(
            route.model, route.model_id
        ),
        "backend": route.model["backend"],
        "model_len": route.model_len,
        "effort": effort[0],
        "effort_source": effort[1],
        "autonomy": autonomy[0],
        "autonomy_source": autonomy[1],
    }


def _native_backend(route: PostRoute) -> Any:
    adapter = route.host.BACKENDS.get(route.model["backend"])
    ok, why = (
        (False, "backend_disabled") if adapter is None else adapter.preflight()
    )
    if not ok:
        msg = (
            "canonical launcher is missing or not executable"
            if why == "launcher_unavailable"
            else f"backend {route.model['backend']} is unavailable: {why}"
        )
        _ = route.reject(503, "launcher_unavailable", msg)
        return None
    return adapter


def _bind_documents(route: PostRoute, ctx: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Закрепляет настройки и изоляцию до проверки окружения и идентификаторов."""
    active = get_active_attachment_set()
    if active is None or not active.documents_present:
        return extra
    host = route.host
    mode = resolve_document_mode(route.model, host.FLEET)
    if mode is None or mode == "inline":
        return extra
    if mode not in ("staged", "text_extract"):
        raise AttachmentError("attachment_type_not_allowed", f"Unsupported document mode: {mode}")
    if ctx["images"] and host._image_proof_reason(route.model, ctx["effort"]):
        raise AttachmentError("attachment_route_format_not_proved", "Формат не доказан")
    ctx["attachment_set"] = active
    ctx["attachment_settings"] = settings_from_mapping(host.FLEET.get("image_limits"), os.environ)
    if mode == "text_extract":
        ctx["extract_documents"] = True
    return dict(extra, force_ephemeral=True)


def _native_inputs(route: PostRoute, ctx: dict[str, Any]) -> Any:
    _ = ctx.pop(_SNAPSHOT_KEY, None)
    _strip_first_progress_spoof(route)
    handler, host = route.handler, route.host
    gated = handler._context_gate(
        route.request, route.model_id, route.model, route.model_len
    )
    if gated is None:
        return None
    route.request, handler._context_pruned = gated
    _strip_first_progress_spoof(route)
    try:
        ctx["images"] = host._collect_images(
            route.request, route.model, ctx["effort"]
        )
    except host.ImageReject as error:
        _ = route.reject(400, error.reason, f"image rejected: {error.reason}")
        return None
    adapter = _native_backend(route)
    if adapter is None:
        return None
    extra = route.request.get("extra_body")
    extra = _bind_documents(route, ctx, cast(dict[str, Any], extra) if isinstance(extra, dict) else {})
    ctx["cwd"] = str(extra.get("cwd") or "")
    ctx["fwd_env"] = handler._forwarded_env(
        extra, route.model_id, route.model_len
    )
    valid = turn_ids_and_resident_ctx(route, ctx, extra, adapter=adapter)
    if valid and "attachment_set" in ctx and (identity := ctx.get("resident_identity")):
        # У файлов срок жизни одного хода. Без chat-id сохраняем одноразовый ключ
        # резолвера, чтобы пул не выбрал общую сессию по одному заголовку субагента.
        if identity.ephemeral and not identity.conversation_id:
            ctx["conversation_id"] = identity.scoped_session_id
    _ = ctx.pop(_SNAPSHOT_KEY, None)
    return adapter if ctx["fwd_env"] is not False and valid else None


def _native_tools(
    route: PostRoute, ctx: dict[str, Any]
) -> list[dict[str, Any]]:
    request, host = route.request, route.host
    messages = request.get("messages")
    ctx["messages"] = messages if isinstance(messages, list) else []
    raw_tools = request.get("tools")
    tools: list[dict[str, Any]] = (
        [
            cast(dict[str, Any], item)
            for item in cast(list[object], raw_tools)
            if isinstance(item, dict)
        ]
        if isinstance(raw_tools, list)
        else []
    )
    ctx["native_payload"] = build_native_turn_payload(request)
    ctx["emulate_tools"] = bool(tools) and not host._tool_choice_none(
        request.get("tool_choice")
    )
    ctx["tool_schemas"] = host.build_tool_schemas(raw_tools)
    return tools


def _render_native(route: PostRoute, ctx: dict[str, Any], adapter: Any) -> bool:
    request, host, handler = route.request, route.host, route.handler
    tools = _native_tools(route, ctx)
    choice, images = request.get("tool_choice"), ctx["images"]
    chat = host.resolve_chat_key(
        request, namespace=host.RPC_NAMESPACE, sources=host.SOURCES_CACHE_KEY_ONLY, lenient=True
    )
    ctx["raw_key"] = chat.value if chat.keyed else request.get("prompt_cache_key")
    ctx["keyed"], ctx["route"] = chat.keyed, chat.route
    active_att = get_active_attachment_set()
    has_att = has_attachments(active_att)
    if (route_kind := attachment_route_kind(active_att, bool(images))) is not None:
        ctx["route"] = route_kind
    elif host._is_title_request(ctx["messages"], tools, request):
        ctx["route"] = "title"
    image_method = (route.model.get("images") or {}).get("method")
    prompt_images = [] if image_method in RESIDENT_INLINE_METHODS else images
    overhead = host.compute_tools_budget_overhead(tools, choice, bool(prompt_images))
    render_ctx = dict(ctx, messages=strip_attachment_payloads(ctx["messages"])) if has_att else ctx
    if ctx.pop("extract_documents", False):
        section = host._inline_attachments.extract_prompt(ctx.pop("attachment_set"), ctx.pop("attachment_settings"))
        render_ctx["messages"].append({"role": "user", "content": section})
    handler._instr_truncated = False
    instr = handler._prompt_guard(render_ctx["messages"], ctx["route"], ctx["raw_key"], ctx["cwd"],
                                  route.model_id, route.model_len, adapter, overhead)
    if instr is None:
        return False
    transcript = safe_transcribe(route, render_ctx, tools, choice, prompt_images)
    if transcript is None:
        return False
    if has_att:
        ctx["prompt"] = render_ctx["prompt"]
    ctx["rpc"] = transcript
    ctx["instr"] = instr if ctx["route"] in ("keyed", "nokey") else (0, "-", 0)
    return True


def _legacy_muse_sleep(
    route: PostRoute, ctx: dict[str, Any], adapter: Any
) -> bool:
    # Существующее транспортное исключение; новая общая политика здесь не вводится.
    if route.model["backend"] != "muse" or any(
        (ctx["requested_turn_id"], ctx["resume_turn_id"], ctx["keyed"])
    ):
        return False
    mode = Path(getattr(adapter, "wrapper", "")).parent / "mode"
    return (
        mode.is_file()
        and mode.read_text(encoding="utf-8", errors="ignore").strip() == "sleep"
    )


def _detach_native(
    route: PostRoute, ctx: dict[str, Any], adapter: Any
) -> bool:
    host = route.host
    return (
        host._is_detached_enabled()
        and (
            host._client_gone is host._DEFAULT_CLIENT_GONE
            or bool(ctx["requested_turn_id"] or ctx["resume_turn_id"])
        )
        and not _legacy_muse_sleep(route, ctx, adapter)
    )


def _create_turn(
    route: PostRoute, ctx: dict[str, Any]
) -> tuple[Any, bool]:
    handler = route.handler
    return route.host.TURN_MANAGER.create_or_attach_turn(
        model=route.model_id,
        backend=route.model["backend"],
        cwd=ctx["cwd"],
        messages=ctx["messages"],
        session_id=execution_session_id(ctx),
        owner_token_hash=route.host._owner_token_hash(handler),
        requested_turn_id=ctx["requested_turn_id"] or None,
        resume_turn_id=ctx["resume_turn_id"] or None,
        stream=bool(route.request.get("stream")),
        emulate_tools=ctx["emulate_tools"],
        idle_timeout_s=handler._effective_idle_timeout_s(),
        safety_cap_s=handler._effective_safety_cap_s(),
        scope_client_turn_id=True,
    )


def _attach_native(
    route: PostRoute, ctx: dict[str, Any], adapter: Any
) -> bool:
    host, handler = route.host, route.handler
    ctx["detach_on_disconnect"] = _detach_native(route, ctx, adapter)
    ctx["managed_turn"], ctx["attached_existing"] = None, False
    if host._is_detached_enabled():
        try:
            ctx["managed_turn"], ctx["attached_existing"] = _create_turn(
                route, ctx
            )
        except PermissionError:
            return route.reject(403, "forbidden", "turn belongs to another token")
        except ValueError as error:
            return route.reject(400, "invalid_request", str(error))
    managed = ctx["managed_turn"]
    handler._active_managed_turn = managed
    if managed is not None:
        managed.is_subagent = handler._is_subagent_request()
        managed.subagent_id = handler._subagent_id()
    ctx["turn_id"] = managed.turn_id if managed is not None else ""
    return bind_managed_execution(route, ctx)


def _serve_native(
    route: PostRoute,
    ctx: dict[str, Any],
    snap: FirstProgressSnapshot | None = None,
) -> None:
    _strip_first_progress_spoof(route)
    _ = ctx.pop(_SNAPSHOT_KEY, None)
    if snap is not None and not ctx.get("attached_existing"):
        ctx[_SNAPSHOT_KEY] = snap

    handler, host = route.handler, route.host
    ctx["request_id"] = handler._trace.request_id if handler._trace else None
    ctx["subagent_id"] = handler._trace.subagent_id if handler._trace else None
    ctx["key_hash"] = (
        host._key_hash(ctx["raw_key"])
        if ctx["route"] == "keyed" and isinstance(ctx["raw_key"], str)
        else ""
    )
    ctx["tag"] = (
        f"client={handler._client_tag()} "
        f"ua={(handler.headers.get('User-Agent') or '-')[:60]}"
    )
    ctx["stream"] = bool(route.request.get("stream"))
    log_route(route, "cli")
    turn_ctx = {k: v for k, v in ctx.items() if k not in _NATIVE_SCRATCH}
    serve = partial(
        handler._serve_sse if ctx["stream"] else handler._serve_json,
        turn_ctx,
    )
    lease = (
        _first_progress_lease(snap)
        if snap is not None and not ctx.get("attached_existing")
        else nullcontext()
    )
    with lease:
        serve_native_with_exec(route, ctx, serve)


def _run_native_scoped(
    route: PostRoute,
    ctx: dict[str, Any],
    adapter: Any,
    snap: FirstProgressSnapshot | None = None,
) -> None:
    with native_payload_scope(ctx.pop("native_payload", None)):
        if not _attach_native(route, ctx, adapter):
            return
        with muse_inflight_scope(
            route, skip=bool(ctx.get("attached_existing"))
        ) as acquired:
            if not acquired:
                reject_muse_inflight(route)
                return
            _serve_native(route, ctx, snap)


def dispatch_route(route: PostRoute, body: PreparedPostBody | None = None) -> None:
    """Разделяет raw passthrough и CLI, не повторяя исполненный POST."""
    with attachment_set_scope(preserve=True):
        ctx: dict[str, Any] | None = None
        try:
            if not selected_route_allowed(route) or not guard_route_payload(route):
                return
            try:
                snap = _resolve_first_progress_snapshot(route)
            except _RejectedFirstProgressHeader:
                return
            ctx = {}
            adapter = route.host.BACKENDS.get(route.model["backend"])
            exec_bound = authorize_route_execution(route, adapter)
            if exec_bound is None:
                return
            if isinstance(adapter, route.host.PassthroughAdapter):
                dispatch_passthrough_entry(route, adapter, body, exec_bound, _passthrough)
                return
            ctx = _native_parameters(route) or {}
            if not ctx:
                return
            adapter = _native_inputs(route, ctx)
            if adapter is None or not apply_exec_plan_to_ctx(route, ctx, exec_bound[0]):
                return
            if _render_native(route, ctx, adapter):
                _run_native_scoped(route, ctx, adapter, snap)
        finally:
            try:
                if ctx is not None:
                    finalize_route_execution(route, ctx)
            finally:
                if (lease := getattr(route.handler, "_attachment_lease", None)) is not None:
                    route.handler._attachment_lease = None
                    lease.release()


def _cleanup_post(context: PostRequestContext) -> None:
    cleanup_post_execution(context)


def dispatch_post(context: PostRequestContext) -> None:
    """Владеет общим cleanup принятого тела, в том числе при раннем отказе."""
    try:
        if not observe_post_contract(context):
            return
        route = resolve_post_route(context)
        if route is not None:
            dispatch_route(route)
    finally:
        _cleanup_post(context)


def handle_post(handler: Any, host: Any) -> None:
    """Точка композиции для короткого do_POST, без обратного импорта server."""
    context = begin_post(handler, host)
    if context is None:
        return
    accepted = False
    try:
        accepted = read_post_request(context)
        if accepted:
            dispatch_post(context)
    finally:
        if not accepted:
            _cleanup_post(context)
