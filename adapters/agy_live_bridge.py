"""Подключение снимка политики AGY к универсальному live-парсеру."""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Mapping
from inspect import signature
from threading import Event, Lock, current_thread
from typing import Literal, TypedDict, Unpack, cast

from core.agy_flag_config import load_agy_turn_policy
from core.agy_tool_guard_flags import AgyFlagSnapshotStore, AgyToolGuardFlags
from core.agy_turn_policy import AgyTurnPolicy, format_effective_policy_receipt
from core.bridge_v1_flags import load_bridge_v1_flags
from core.request_id import current_request_id, sanitize_upstream_request_id
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.tool_post_call_policy import EchoPolicyMode, PostCallPolicy
from core.turn_outcome_contract import TurnOutcome, classify_parser_error_kind, format_turn_done_fields

__all__ = (
    "agy_post_call_policy", "build_agy_live_bridge", "get_default_flag_store", "reset_default_flag_store",
    "format_cold_live_invalidated_err", "format_turn_done_diagnostics", "load_live_turn_policy",
    "log_effective_policy_if_enabled", "log_turn_outcome_correlation", "resolve_turn_req_id",
)

_logger = logging.getLogger(__name__)
_default_flag_store: AgyFlagSnapshotStore | None = None
_flag_store_lock = Lock()
_PolicyEvent = Literal["startup", "reload", "disabled", "snapshot"]


class _LiveFlagSnapshotStore(AgyFlagSnapshotStore):
    def _run(self, stop_event: Event) -> None:
        current_thread().name = "agy-live-guard-flags"
        super()._run(stop_event)


class _LiveBridgeOptions(TypedDict, total=False):
    flag_store: AgyFlagSnapshotStore | None
    turn_policy: AgyTurnPolicy | None
    req_id: str


def get_default_flag_store() -> AgyFlagSnapshotStore:
    global _default_flag_store
    if (store := _default_flag_store) is not None:
        return store
    with _flag_store_lock:
        if _default_flag_store is None:
            store = _LiveFlagSnapshotStore()
            store.start()
            _default_flag_store = store
        return _default_flag_store


def reset_default_flag_store() -> None:
    global _default_flag_store
    with _flag_store_lock:
        if _default_flag_store is not None:
            _default_flag_store.stop()
            _default_flag_store = None


def agy_post_call_policy(flags: AgyToolGuardFlags) -> PostCallPolicy:
    return PostCallPolicy(
        cutoff_enabled=flags.post_call_cutoff_enabled,
        json_repair_enabled=flags.repair_enabled,
        tail_scan_enabled=flags.tail_scan_enabled,
        envelope_normalization_enabled=flags.envelope_hoist_enabled,
        envelope_conflict_guard_enabled=flags.envelope_conflict_guard_enabled,
        echo_dedup_mode=EchoPolicyMode(flags.echo_dedup_mode),
    )


def load_live_turn_policy(*, env: Mapping[str, str] | None = None, generation: int = 0) -> AgyTurnPolicy:
    return load_agy_turn_policy(env=env, generation=generation)


def _log_effective_policy(
    policy: AgyTurnPolicy, event: _PolicyEvent, flags: AgyToolGuardFlags | None, *, req_id: str | None = None,
) -> dict[str, object] | None:
    if not policy.diagnostics_enabled:
        return None
    turn_flags = None if flags is None else {
        "cap_cutoff_enabled": flags.cap_cutoff_enabled,
        "post_call_cutoff_enabled": flags.post_call_cutoff_enabled,
        "tool_json_repair_enabled": flags.repair_enabled,
    }
    receipt = format_effective_policy_receipt(policy, event=event, turn_flags=turn_flags)
    if req_id is not None:
        safe_req_id = sanitize_upstream_request_id(req_id) or "none"
        _logger.info("agy_effective_policy req_id=%s receipt=%s", safe_req_id, receipt, extra={"req_id": safe_req_id, "receipt": receipt})
    else:
        _logger.info("agy_effective_policy receipt=%s", receipt, extra={"receipt": receipt})
    return receipt


def log_effective_policy_if_enabled(
    policy: AgyTurnPolicy, *, event: _PolicyEvent = "snapshot", flags: AgyToolGuardFlags | None = None,
) -> dict[str, object] | None:
    return _log_effective_policy(policy, event, flags)


def log_turn_outcome_correlation(policy: AgyTurnPolicy, *, req_id: str, lane: str, outcome: str) -> None:
    if not policy.diagnostics_enabled:
        return
    fields = {
        "req_id": sanitize_upstream_request_id(req_id) or "none",
        "lane": sanitize_upstream_request_id(lane) or "none",
        "outcome": sanitize_upstream_request_id(outcome) or "none",
        "generation": policy.generation,
    }
    _logger.info(
        "agy_turn_outcome_correlation req_id=%(req_id)s lane=%(lane)s outcome=%(outcome)s generation=%(generation)d",
        fields, extra=fields,
    )


def resolve_turn_req_id(req_id: str = "") -> str:
    return req_id or current_request_id.get() or ""


_resolve_req_id = resolve_turn_req_id


def _observe_enabled() -> bool:
    try:
        return load_bridge_v1_flags().observe_enabled is True
    except Exception:
        return False


def _call_contract[T](fn: Callable[..., T], fields: Mapping[str, object]) -> T:
    params = signature(fn).parameters
    return fn(**{name: fields[name] for name in params if name in fields})


def _result_field(result: object, name: str, default: object) -> object:
    if isinstance(result, Mapping):
        return cast(Mapping[object, object], result).get(name, default)
    return getattr(result, name, default)


def _make_turn_outcome(result: object, fields: Mapping[str, object]) -> TurnOutcome:
    state = _result_field(result, "state", "unknown")
    state = (sanitize_upstream_request_id(state) if isinstance(state, str) else None) or "unknown"
    rc = _result_field(result, "rc", 0)
    rc = rc if isinstance(rc, int) else 0
    err = _result_field(result, "err", "")
    err = err if isinstance(err, str) else ""
    explicit = _result_field(result, "error_kind", "")
    explicit = explicit if isinstance(explicit, str) else ""
    kind = _call_contract(classify_parser_error_kind, {
        "result": result, "state": state, "rc": rc,
        "err": err, "err_text": err, "error_text": err, "message": err,
        "error": err, "parser_error": err,
        "error_kind": explicit, "explicit_error_kind": explicit, "explicit": explicit,
    })
    outcome_kind = "ok" if state in ("ok", "completed", "done") and rc == 0 else (kind if isinstance(kind, str) and kind else "infra_error")
    return _call_contract(TurnOutcome, {
        **fields, "kind": outcome_kind, "state": state, "outcome": state, "rc": rc,
        "error_kind": explicit or kind, "parser_error_kind": kind,
    })


def _format_done_suffix(fields: object) -> str:
    if isinstance(fields, str):
        return f" {fields.strip()}" if fields.strip() else ""
    if isinstance(fields, Mapping):
        return "".join(f" {key}={value}" for key, value in cast(Mapping[str, object], fields).items())
    return ""


def format_turn_done_diagnostics(
    result: object, *, req_id: str = "", lane_state: str = "unknown", isolation_mode: str = "off",
    repair_enabled: bool | None = None,
) -> str:
    if not _observe_enabled():
        return ""
    safe_req_id = sanitize_upstream_request_id(resolve_turn_req_id(req_id)) or ""
    fields: dict[str, object] = {
        "req_id": safe_req_id, "request_id": safe_req_id,
        "lane_state": sanitize_upstream_request_id(lane_state) or "unknown",
        "isolation_mode": sanitize_upstream_request_id(isolation_mode) or "off",
        "repair_enabled": repair_enabled, "effective_json_repair_enabled": repair_enabled,
    }
    try:
        outcome = _make_turn_outcome(result, fields)
        return _format_done_suffix(_call_contract(format_turn_done_fields, {
            **fields, "outcome": outcome, "turn_outcome": outcome, "result": outcome,
            "observe_enabled": True, "enabled": True,
        }))
    except (TypeError, ValueError):
        return ""


def _log_repair_state(req_id: str, repair_enabled: bool, emulate_tools: bool) -> None:
    fields = {
        "req_id": sanitize_upstream_request_id(req_id) or "none",
        "effective_json_repair_enabled": repair_enabled,
        "emulate_tools": emulate_tools,
    }
    _logger.info(
        "agy_live_repair_state req_id=%(req_id)s effective_json_repair_enabled=%(effective_json_repair_enabled)s emulate_tools=%(emulate_tools)s",
        fields, extra=fields,
    )


def format_cold_live_invalidated_err(exc: Exception, *, req_id: str = "", policy: AgyTurnPolicy | None = None) -> str:
    if policy is not None and policy.diagnostics_enabled:
        log_turn_outcome_correlation(policy, req_id=resolve_turn_req_id(req_id), lane="cold", outcome="live_invalidated")
    return str(exc)[:500]


def build_agy_live_bridge(
    *,
    emulate_tools: bool,
    sse_writer: Callable[[str, str], object] | None,
    tool_schemas: Mapping[str, object] | None = None,
    tool_choice: object = None,
    **options: Unpack[_LiveBridgeOptions],
) -> LiveToolStreamBridge:
    if options.keys() - {"flag_store", "turn_policy", "req_id"}:
        raise TypeError("build_agy_live_bridge got an unexpected keyword argument")
    flag_store = options.get("flag_store")
    turn_policy = options.get("turn_policy")
    req_id = options.get("req_id", "")
    flags = None
    if emulate_tools:
        store = get_default_flag_store() if flag_store is None else flag_store
        flags = store.current()
    if turn_policy is not None and turn_policy.diagnostics_enabled:
        resolved = resolve_turn_req_id(req_id)
        _ = _log_effective_policy(turn_policy, "snapshot", flags, req_id=resolved)
    if flags is None:
        if turn_policy is None:
            return LiveToolStreamBridge(emulate_tools=emulate_tools, sse_writer=sse_writer, tool_schemas=tool_schemas, tool_choice=tool_choice)
        post_call_policy = PostCallPolicy(envelope_reconstruct_enabled=turn_policy.envelope_reconstruct_enabled)
    else:
        post_call_policy = agy_post_call_policy(flags)
        if turn_policy is not None:
            post_call_policy = dataclasses.replace(post_call_policy, envelope_reconstruct_enabled=turn_policy.envelope_reconstruct_enabled)
        if _observe_enabled():
            _log_repair_state(resolve_turn_req_id(req_id), post_call_policy.json_repair_enabled, emulate_tools)
    return LiveToolStreamBridge.from_policy(
        emulate_tools=emulate_tools, sse_writer=sse_writer, post_call_policy=post_call_policy,
        tool_schemas=tool_schemas, tool_choice=tool_choice,
    )
