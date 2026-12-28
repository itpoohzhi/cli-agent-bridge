"""Композиция универсального цикла, разрешений и операторских настроек."""
from __future__ import annotations

# pyright: strict, reportAny=false, reportExplicitAny=false

from collections.abc import Callable, Mapping
import json
import os
import threading
import time
from typing import Any, cast

from core.exec_loop_events import BoundedSseFramer as BoundedSseFramer
from core.exec_loop_fsm import ExecLoopEvent, ExecLoopFsm
from core.exec_loop_runner import ExecLoopRunner
from core.exec_loop_transport import (
    CliServerLoopTransport, CliSlotGate, CliTransportPolicy, invoke_cli_backend_adapter,
)
from core.exec_profile_telemetry import get_exec_telemetry
from core.exec_loop_tools_exec import ExecLoopToolRuntime
from core.exec_loop_types import AdapterInvokeFn, ExecLoopContext, ExecLoopLimits, LoopOutcome, LoopSinkProtocol
from core.exec_profile_config import (
    FLAG_EXEC_CODER_UNRESTRICTED as FLAG_EXEC_CODER_UNRESTRICTED,
    FLAG_EXEC_SERVER_LOOP as FLAG_EXEC_SERVER_LOOP,
    is_coder_unrestricted_enabled as is_coder_unrestricted_enabled,
    is_server_loop_enabled as is_server_loop_enabled,
)
from core.exec_profile_dispatch import authorize_route_execution, release_route_execution
from core.exec_profile_host import get_exec_service
from core.exec_profile_http import reject_exec_error
from core.exec_profile_sessions import ExecTurnLease
from core.exec_profile_types import ERR_EXEC_PROFILE_FORBIDDEN, ERR_INVALID_EXEC_CWD, ExecConfigSnapshot, ExecPlan
from core.http_post_routing import PostRoute, PreparedPostBody, prepare_route_request
from core.turn_dispatch import active_attempt_route_key, active_attempt_sizing
from core.zero_canon_fs import resolve_hub_dynamic_config


def _dynamic_limits(environ: Mapping[str, str]) -> Mapping[str, object]:
    """Прочитать необязательные динамические лимиты без изменения конфигурации."""
    try:
        value = cast(object, json.loads(resolve_hub_dynamic_config(environ).read_bytes()))
    except (OSError, ValueError, RecursionError):
        return {}
    return cast(Mapping[str, object], value) if isinstance(value, dict) else {}


def _positive(value: object, default: float, *, integer: bool = False) -> float:
    """Отклонить логические, бесконечные, нулевые и дробные целочисленные лимиты."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return default
    try:
        number = float(value)
        if not 0 < number < float("inf") or (integer and not number.is_integer()):
            return default
        return number
    except (ValueError, OverflowError):
        return default


class _KillSwitchPoller:
    """Cache revocation per loop; serialize refreshes across drain and keepalive."""

    def __init__(self, ttl_s: float = 0.5, *, check: Callable[[], bool] | None = None) -> None:
        env = os.environ
        config = _dynamic_limits(env)
        nested = config.get("exec_server_loop")
        settings: Mapping[str, object] = cast(Mapping[str, object], nested) if isinstance(nested, dict) else {}
        key = "BRIDGE_EXEC_LOOP_KILL_SWITCH_TTL_S"
        value = settings.get("kill_switch_ttl_s", settings.get(key, config.get(key, env.get(key))))
        self._ttl_s: float = _positive(value, ttl_s)
        self._check: Callable[[], bool] = check if check is not None else lambda: not is_server_loop_enabled()
        self._lock: threading.Lock = threading.Lock()
        self._deadline: float = float("-inf")
        self._revoked: bool = False

    def __call__(self) -> bool:
        """Read operator flags at most once per TTL, including the first call."""
        with self._lock:
            now = time.monotonic()
            if now >= self._deadline:
                self._revoked = self._check()
                self._deadline = now + self._ttl_s
            return self._revoked


def _session_cap(snap: ExecConfigSnapshot | None) -> float:
    """Разрешить общий бюджет независимо от таймаута отдельного инструмента."""
    return snap.safety_cap_s if snap is not None and snap.safety_cap_s > 0 else ExecLoopLimits().tool_timeout_s


def resolve_loop_limits(snap: ExecConfigSnapshot | None, *,
                        environ: Mapping[str, str] | None = None) -> ExecLoopLimits:
    """Разрешить приоритет dynamic_config > env > безопасные значения SSOT."""
    env = os.environ if environ is None else environ
    config = _dynamic_limits(env)
    nested = config.get("exec_server_loop")
    settings: Mapping[str, object] = cast(Mapping[str, object], nested) if isinstance(nested, dict) else {}
    defaults = ExecLoopLimits()
    session_cap = _session_cap(snap)
    values: list[float] = []
    for key, fallback, integer in (
        ("max_turns", float(defaults.max_turns), True),
        ("tool_timeout_s", session_cap, False),
        ("tool_output_max_bytes", float(defaults.tool_output_max_bytes), True),
        ("keepalive_interval_s", defaults.keepalive_interval_s, False),
    ):
        env_key = "BRIDGE_EXEC_LOOP_" + key.upper()
        value = settings.get(key, settings.get(env_key, config.get(env_key, env.get(env_key))))
        values.append(_positive(value, fallback, integer=integer))
    return ExecLoopLimits(max_turns=int(values[0]), tool_timeout_s=min(values[1], session_cap),
                          tool_output_max_bytes=int(values[2]), keepalive_interval_s=values[3])


def _client_sink(route: PostRoute) -> LoopSinkProtocol:
    """Создать приёмник и поддержать тестовые host без trace-помощника."""
    trace_headers = getattr(route.host, "_trace_headers", None)
    extra: object = trace_headers(getattr(route.handler, "_trace", None)) if callable(trace_headers) else {}
    return cast(LoopSinkProtocol, route.host._HandlerSink(route.handler, extra_headers=extra))


def _build_loop_ctx(route: PostRoute, body: PreparedPostBody | None,
                    plan: ExecPlan, snap: ExecConfigSnapshot) -> tuple[ExecLoopContext, dict[str, object]]:
    """Подготовить контекст цикла и нормализованный запрос маршрута."""
    unrestricted = is_coder_unrestricted_enabled()
    limits = resolve_loop_limits(snap)
    prepared_req = dict(body.request if body is not None else route.request)
    sizing = getattr(route, "sizing_decision", None)
    if route.host.flag_enabled("BRIDGE_TRANSPORT_ROUTING_ENABLED"):
        prepared_req = prepare_route_request(prepared_req, route.model, route.model_id, route.alias_effort, sizing_decision=sizing)
    ctx = ExecLoopContext(profile=plan.effective_profile, canonical_cwd=plan.canonical_cwd or "",
                          sensitive_roots=snap.sensitive_roots, unrestricted_coder=unrestricted,
                          limits=limits, model_id=route.model_id,
                          stream=bool(prepared_req.get("stream")),
                          request_id=str(getattr(route.handler, "_request_id", "")))
    return ctx, prepared_req


def _on_cli_busy() -> None:
    _ = get_exec_telemetry().inc("busy_503")


_CLI_SLOT_GATE = CliSlotGate(on_busy=_on_cli_busy)


def _make_loop_callbacks(route: PostRoute, adapter: Any, sink: LoopSinkProtocol,
                         plan: ExecPlan | None = None, snap: ExecConfigSnapshot | None = None) -> tuple[
    Callable[[], bool], Callable[[], bool], AdapterInvokeFn,
]:
    """Собрать проверки отмены/kill-switch и однократный вызов HTTP или CLI адаптера."""
    def cancelled() -> bool:
        event = getattr(route.handler, "_cancel_event", None)
        return sink.client_gone() or bool(event is not None and event.is_set())

    def revoked() -> bool:
        service = get_exec_service(route.handler)
        return not is_server_loop_enabled() or service is None or not service.is_enabled()

    if callable(getattr(adapter, "execute_turn", None)) and not callable(getattr(adapter, "handle", None)):
        protocol = str(plan.exec_protocol or getattr(adapter, "_protocol", "") or "cli") if plan else "cli"
        policy = CliTransportPolicy(
            max_slots=snap.cli_coder_max_slots if snap is not None else 20,
            rss_watermark_bytes=snap.cli_rss_watermark_bytes if snap is not None else 512 * 1024 * 1024,
        )
        backend_id = str(route.model.get("backend") or "")
        target_model = str(route.model.get("model") or route.model_id)
        cwd, rid = (plan.canonical_cwd or "") if plan else "", str(getattr(route.handler, "_request_id", ""))
        cancel_ev = getattr(route.handler, "_cancel_event", None)
        def _call_cli(request: Mapping[str, object], raw_body: bytes, headers: Mapping[str, str], target_sink: LoopSinkProtocol) -> None:
            del raw_body, headers
            effort = route.alias_effort or str(request.get("reasoning_effort") or request.get("effort") or "medium")
            invoke_cli_backend_adapter(
                adapter, request, model_id=route.model_id, target_model=target_model,
                effort=effort, cwd=cwd, backend_id=backend_id, request_id=rid, cancel_event=cancel_ev, sink=target_sink,
            )
        return cancelled, revoked, CliServerLoopTransport(protocol, _call_cli, policy=policy, gate=_CLI_SLOT_GATE).invoke

    def invoke(request: Mapping[str, object], raw_body: bytes,
               headers: Mapping[str, str], sink: LoopSinkProtocol) -> None:
        adapter.handle(path=route.handler.path, raw_body=raw_body,
                       request=request, headers=headers, sink=sink)

    return cancelled, revoked, invoke


def _run_loop(route: PostRoute, adapter: Any, body: PreparedPostBody | None,
              plan: ExecPlan, snap: ExecConfigSnapshot) -> LoopOutcome:
    """Снять admission-снимок и связать транспорт с универсальным runtime."""
    sink = _client_sink(route)
    ctx, prepared_req = _build_loop_ctx(route, body, plan, snap)
    cancelled, revoked, invoke = _make_loop_callbacks(route, adapter, sink, plan=plan, snap=snap)
    poller = _KillSwitchPoller(check=revoked)
    runtime = ExecLoopToolRuntime(cancel_check=lambda: cancelled() or poller(),
                                  deadline_s=time.monotonic() + _session_cap(snap))
    runner = ExecLoopRunner(invoke, runtime, cancel_check=cancelled, kill_switch_check=poller)
    sizing = getattr(route, "sizing_decision", None)
    route_model: object = getattr(route, "model", None)
    backend_id = str(cast(Mapping[str, object], route_model).get("backend") or "") if isinstance(route_model, Mapping) else ""
    tok = active_attempt_sizing.set(sizing) if sizing is not None else None
    rtok = active_attempt_route_key.set((backend_id, route.model_id)) if sizing is not None else None
    try:
        return runner.run(ctx, prepared_req, dict(route.handler.headers.items()), sink)
    finally:
        if rtok is not None:
            active_attempt_route_key.reset(rtok)
        if tok is not None:
            active_attempt_sizing.reset(tok)


def serve_passthrough_with_exec(route: PostRoute, adapter: Any, body: PreparedPostBody | None,
                                exec_bound: tuple[ExecPlan | None, ExecTurnLease | None]) -> None:
    """Повторно проверить lease и закрыть повторные попытки после возможного эффекта."""
    setattr(route.handler, "_exec_possible_effect", False)
    plan, lease = exec_bound
    service = get_exec_service(route.handler)
    if plan is None or lease is None or service is None or not service.revalidate_lease(lease):
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "execution lease revoked")
        return
    if not plan.canonical_cwd or not os.path.isabs(plan.canonical_cwd):
        reject_exec_error(route.handler, 400, ERR_INVALID_EXEC_CWD, "execution cwd is missing")
        return
    if not lease.mark_possible_effect():
        reject_exec_error(route.handler, 403, ERR_EXEC_PROFILE_FORBIDDEN, "execution lease is not authorized")
        return
    lease_key = str(getattr(lease, "lease_id", None) or f"lease-{id(lease)}")
    fsm = ExecLoopFsm(lease_key, epoch=1)
    _ = fsm.advance(lease_key, 1, ExecLoopEvent.START_EFFECT)
    setattr(route.handler, "_exec_possible_effect", True)
    try:
        outcome = _run_loop(route, adapter, body, plan, service.load_snapshot())
    except BaseException:
        _ = fsm.advance(lease_key, 1, ExecLoopEvent.LIVE_INVALIDATED)
        lease.mark_unknown()
        raise
    if outcome.ok:
        _ = fsm.advance(lease_key, 1, ExecLoopEvent.COMPLETE)
        lease.mark_completed()
    else:
        _ = fsm.advance(lease_key, 1, ExecLoopEvent.HTTP_502)
        lease.mark_unknown()


def dispatch_bound_route(route: PostRoute, adapter: Any, body: PreparedPostBody | None,
                         exec_bound: tuple[ExecPlan | None, ExecTurnLease | None],
                         legacy_fn: Callable[[PostRoute, Any, PreparedPostBody | None], None]) -> bool:
    """Направить SERVER_LOOP до нативного пути; True означает, что запрос уже обслужен."""
    plan = exec_bound[0]
    caps = plan.capabilities if plan is not None else None
    is_server_loop = (
        plan is not None
        and plan.execution_mode == "server"
        and caps is not None
        and caps.translator_id == "exec-server-loop"
    )
    if is_server_loop:
        serve_passthrough_with_exec(route, adapter, body, exec_bound)
        return True
    if isinstance(adapter, route.host.PassthroughAdapter):
        dispatch_passthrough_entry(route, adapter, body, exec_bound, legacy_fn)
        return True
    return False


def dispatch_passthrough_entry(route: PostRoute, adapter: Any, body: PreparedPostBody | None,
                               exec_bound: tuple[ExecPlan | None, ExecTurnLease | None],
                               legacy_fn: Callable[[PostRoute, Any, PreparedPostBody | None], None]) -> None:
    """Направить только серверный execution-план в новый цикл."""
    setattr(route.handler, "_exec_possible_effect", False)
    if exec_bound[0] is not None and exec_bound[0].execution_mode == "server":
        serve_passthrough_with_exec(route, adapter, body, exec_bound)
    else:
        legacy_fn(route, adapter, body)


def dispatch_passthrough_attempt(selected: Any, adapter: Any, body: Any,
                                 *args: Any, **kwargs: Any) -> None:
    """Связать spec и два callback позиционно либо по имени без шестого параметра."""
    setattr(selected.handler, "_exec_possible_effect", False)
    names = ("spec", "legacy_fn", "route_fn")
    bound: dict[str, Any] = dict(zip(names, args))
    if len(args) > len(names) or bound.keys() & kwargs.keys() or kwargs.keys() - set(names):
        raise TypeError("invalid passthrough attempt arguments")
    bound.update(kwargs)
    if bound.keys() != set(names):
        raise TypeError("spec, legacy_fn and route_fn are required")
    spec, legacy_fn, route_fn = (bound[name] for name in names)
    if isinstance(adapter, selected.host.PassthroughAdapter) and spec.credential_ref is not None:
        try:
            exec_bound = authorize_route_execution(selected, adapter)
            if exec_bound is None:
                return
            dispatch_passthrough_entry(selected, adapter, body, exec_bound, legacy_fn)
        finally:
            release_route_execution(selected.handler)
    else:
        route_fn(selected, body)


def exec_effect_blocks_failover(handler: Any) -> bool:
    """Запретить failover после перехода в POSSIBLE_EFFECT."""
    return bool(getattr(handler, "_exec_possible_effect", False))
