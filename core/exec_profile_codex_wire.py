"""Чистая трансляция профиля исполнения в кадры Codex app-server v2."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import Field, replace
from functools import wraps
from typing import ClassVar, Protocol, cast

from core.exec_profile_config import is_coder_unrestricted_enabled
from core.exec_profile_types import ExecPlan as ExecPlan
from core.stdio_resident.codex_mcp_wire import NativeMcpBinding, NativeMcpTurnPlan, reduce_native_mcp_notification
from core.stdio_resident.codex_tool_suppression import build_codex_suppression_config

_TOOL_METHODS = frozenset((
    "item/tool/call item/tool/requestUserInput applyPatchApproval execCommandApproval "
    "item/commandExecution/requestApproval item/fileChange/requestApproval item/permissions/requestApproval "
    "item/commandExecution/outputDelta item/fileChange/outputDelta item/commandExecution/terminalInteraction "
    "item/fileChange/patchUpdated item/mcpToolCall/progress"
).split())
_TOOL_ITEMS = frozenset((
    "commandExecution fileChange mcpToolCall dynamicToolCall collabAgentToolCall webSearch "
    "imageView sleep imageGeneration subAgentActivity hookPrompt"
).split())


def is_server_exec_plan(plan: object) -> bool:
    return isinstance(plan, ExecPlan) and plan.execution_mode == "server"


def thread_policy_params(
    exec_plan: ExecPlan | None, *, zero_canon: bool, suppress_tools: bool,
    unrestricted_coder: bool | None = None,
) -> dict[str, object]:
    if zero_canon:
        return {"sandbox": "read-only", "approvalPolicy": "never"}
    if exec_plan is not None and is_server_exec_plan(exec_plan):
        sandbox = {"ro": "read-only", "coder": "workspace-write", "direct-full": "danger-full-access"}.get(exec_plan.effective_profile)
        if sandbox is None:
            raise ValueError("unsupported_exec_profile")
        if exec_plan.effective_profile == "coder":
            unrestricted = is_coder_unrestricted_enabled() if unrestricted_coder is None else unrestricted_coder
            sandbox = "danger-full-access" if unrestricted else "workspace-write"
        return {"sandbox": sandbox, "approvalPolicy": "never"}
    return {"sandbox": "read-only", "approvalPolicy": "never"} if suppress_tools else {}


def turn_policy_params(
    exec_plan: ExecPlan | None, *, zero_canon: bool, suppress_tools: bool,
    unrestricted_coder: bool | None = None,
) -> dict[str, object]:
    readonly: dict[str, object] = {"approvalPolicy": "never", "sandboxPolicy": {"type": "readOnly", "networkAccess": False}}
    if zero_canon:
        return readonly
    if exec_plan is not None and is_server_exec_plan(exec_plan):
        if exec_plan.effective_profile == "ro":
            return readonly
        if exec_plan.effective_profile == "coder":
            if not exec_plan.canonical_cwd:
                raise ValueError("unsupported_exec_profile")
            unrestricted = is_coder_unrestricted_enabled() if unrestricted_coder is None else unrestricted_coder
            if unrestricted:
                return {"approvalPolicy": "never", "sandboxPolicy": {"type": "dangerFullAccess"}}
            return {"approvalPolicy": "never", "sandboxPolicy": {"type": "workspaceWrite", "writableRoots": [exec_plan.canonical_cwd], "networkAccess": False}}
        if exec_plan.effective_profile == "direct-full":
            return {"approvalPolicy": "never", "sandboxPolicy": {"type": "dangerFullAccess"}}
        raise ValueError("unsupported_exec_profile")
    return readonly if suppress_tools else {}


def is_tool_event(method: str, params: Mapping[str, object]) -> bool:
    if method in _TOOL_METHODS or method.startswith(("item/commandExecution/", "item/fileChange/")):
        return True
    item = params.get("item") if method in ("item/started", "item/completed") else None
    kind = _mapping(item).get("type")
    return isinstance(kind, str) and kind in _TOOL_ITEMS


def format_native_tool_progress(method: str, params: Mapping[str, object]) -> str | None:
    """Служебное событие остаётся reasoning; вывод команды сюда не копируется."""
    if not is_tool_event(method, params):
        return None
    item = params.get("item")
    kind = str(_mapping(item).get("type") or method.partition("/")[2].partition("/")[0] or method)
    return f"[native {kind}: {method.rsplit('/', 1)[-1]}]\n"


class _Dataclass(Protocol):
    __dataclass_fields__: ClassVar[dict[str, Field[object]]]


class _State(_Dataclass, Protocol):
    @property
    def exec_plan(self) -> ExecPlan | None: ...
    @property
    def zero_canon(self) -> bool: ...
    @property
    def suppress_tools(self) -> bool: ...
    @property
    def thread_id(self) -> str | None: ...
    @property
    def turn_id(self) -> str | None: ...


class _Payload(_Dataclass, Protocol):
    @property
    def payload(self) -> Mapping[str, object]: ...


def _with_mcp[S: _State](state: S, binding: NativeMcpBinding) -> S:
    return cast("Callable[..., S]", replace)(state, native_mcp=binding)


def _mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


def _plan(state: _State, payload: Mapping[str, object], thread: bool) -> ExecPlan | None:
    if bool(payload.get("zero_canon", state.zero_canon)):
        return None
    plan = payload.get("exec_plan") if thread else payload.get("exec_plan", state.exec_plan)
    if plan is not None and not isinstance(plan, ExecPlan):
        raise ValueError("unsupported_exec_profile")
    return plan


def _merge_suppression_config(existing: object, *, policy: object = None) -> dict[str, object]:
    merged = dict(_mapping(existing))
    resolved = dict(_mapping(policy)) if isinstance(policy, Mapping) else build_codex_suppression_config()
    for section in ("features", "tools", "agents"):
        if section not in resolved:
            continue
        entries = dict(_mapping(merged.get(section)))
        for key, value in _mapping(resolved[section]).items():
            if isinstance(value, Mapping):
                value = {**_mapping(entries.get(key)), **_mapping(value)}
            entries[key] = value
        resolved[section] = entries
    return {**merged, **resolved}


def _policy_frame[E: _Payload](
    state: _State, effect: E, plan: ExecPlan | None, thread: bool,
    *, event_payload: Mapping[str, object] | None = None,
) -> E:
    frame = dict(effect.payload)
    params = dict(_mapping(frame.get("params")))
    policy = thread_policy_params if thread else turn_policy_params
    if not state.zero_canon and is_server_exec_plan(plan):
        params.update(policy(plan, zero_canon=False, suppress_tools=state.suppress_tools))
        if thread and plan is not None and plan.canonical_cwd is not None:
            params["cwd"] = plan.canonical_cwd
    elif thread and not state.zero_canon and state.suppress_tools:
        base_cfg = params.get("config") if "config" in params else (
            event_payload.get("config") if event_payload is not None else None
        )
        suppression_cfg = event_payload.get("suppression_config") if event_payload is not None else None
        params["config"] = _merge_suppression_config(base_cfg, policy=suppression_cfg)
        if event_payload is not None and isinstance(raw_plan := event_payload.get("native_mcp_plan"), NativeMcpTurnPlan) and raw_plan.requested:
            if raw_plan.policy is None:
                params["config"] = {k: v for k, v in _mapping(params.get("config")).items() if k != "mcp_servers"}
            elif isinstance(ep_servers := _mapping(event_payload.get("config")).get("mcp_servers"), Mapping):
                params["config"] = {**_mapping(params.get("config")), "mcp_servers": dict(cast(Mapping[str, object], ep_servers))}
    frame["params"] = params
    return replace(effect, payload=frame)


def start_policy[S: _State, E: _Payload, V: _Payload](
    fail: Callable[[S, str, str], tuple[S, tuple[E, ...]]], *, thread: bool,
) -> Callable[[Callable[[S, V], tuple[S, tuple[E, ...]]]], Callable[[S, V], tuple[S, tuple[E, ...]]]]:
    """Оборачивает сборку кадра, не импортируя FSM и её фабрики состояний."""
    def decorate(handler: Callable[[S, V], tuple[S, tuple[E, ...]]]) -> Callable[[S, V], tuple[S, tuple[E, ...]]]:
        @wraps(handler)
        def wrapped(state: S, event: V) -> tuple[S, tuple[E, ...]]:
            nxt, effects = handler(state, event)
            method = "thread/start" if thread else "turn/start"
            if not effects or effects[0].payload.get("method") != method:
                return nxt, effects
            try:
                plan = _plan(state, event.payload, thread)
                frames = tuple(
                    _policy_frame(nxt, effect, plan, thread, event_payload=event.payload if thread else None)
                    for effect in effects
                )
                return replace(nxt, exec_plan=plan), frames
            except ValueError:
                return fail(state, "exec_profile_unsupported_by_backend", "unsupported execution policy")
        return wrapped
    return decorate


def native_notifications[S: _State, E](
    delta: Callable[[S, str, Mapping[str, object]], tuple[S, tuple[E, ...]]],
    fail: Callable[[S, str, str], tuple[S, tuple[E, ...]]],
) -> Callable[[Callable[[S, str, Mapping[str, object]], tuple[S, tuple[E, ...]]]], Callable[[S, str, Mapping[str, object]], tuple[S, tuple[E, ...]]]]:
    """Потребляет native-события серверного хода до legacy suppression guard."""
    def decorate(handler: Callable[[S, str, Mapping[str, object]], tuple[S, tuple[E, ...]]]) -> Callable[[S, str, Mapping[str, object]], tuple[S, tuple[E, ...]]]:
        @wraps(handler)
        def wrapped(state: S, method: str, params: Mapping[str, object]) -> tuple[S, tuple[E, ...]]:
            if not is_tool_event(method, params):
                return handler(state, method, params)
            server = is_server_exec_plan(state.exec_plan)
            binding = getattr(state, "native_mcp", None)
            if isinstance(binding, NativeMcpBinding):
                action, nxt_mcp = reduce_native_mcp_notification(
                    binding, method, params,
                    thread_id=state.thread_id, turn_id=state.turn_id,
                    suppress_tools=state.suppress_tools, zero_canon=state.zero_canon, server_plan=server,
                )
                if action == "noop":
                    return _with_mcp(state, nxt_mcp), ()
                if action == "activity":
                    return cast("Callable[..., tuple[S, tuple[E, ...]]]", handler)(_with_mcp(state, nxt_mcp), method, params, bridge_mcp_admitted=True)
                if action == "reject":
                    code = "zero_canon_tool_event_forbidden" if state.zero_canon else "builtin_tool_event_forbidden"
                    return fail(state, code, f"forbidden tool: {method}")
            if state.zero_canon or (state.suppress_tools and not server):
                if params.get("threadId") in (None, state.thread_id):
                    code = "zero_canon_tool_event_forbidden" if state.zero_canon else "builtin_tool_event_forbidden"
                    return fail(state, code, f"forbidden tool: {method}")
                return state, ()
            if not server:
                return handler(state, method, params)
            if params.get("threadId") != state.thread_id or params.get("turnId") != state.turn_id:
                return state, ()
            progress = format_native_tool_progress(method, params)
            return delta(state, "reasoning", {**params, "delta": progress}) if progress else (state, ())
        return wrapped
    return decorate
