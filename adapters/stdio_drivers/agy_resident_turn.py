from __future__ import annotations

import dataclasses
import logging
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, TypeVar, cast

from adapters.stdio_drivers.agy_admission import (
    AdmissionOutcome,
    PendingAdmissionTable,
    admit_slot_unlocked,
    is_aux_zero_tool,
    is_unlocked_admit_enabled,
)
from adapters.stdio_drivers.agy_frame_policy import decision_telemetry_fields
from adapters.stdio_drivers.agy_pool_eligibility import PoolAction
from adapters.stdio_drivers.agy_pool_session import PoolFrame
from adapters.stdio_drivers.agy_standby_adapter import (
    active_agy_standby_count,
    agy_standby_profile,
    claim_agy_standby,
    is_agy_demand_standby_enabled,
)
from core.agy_native_early_stop import EpochEarlyStopLatch, NATIVE_TOOL_EARLY_STOP_ERR
from core.agy_resident_home import PoolPolicy, compute_host_budget
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext, TurnResult
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.malformed_tool_policy import (
    SlotRetentionVerdict,
    decide_malformed_tool_action,
    is_parse_error_payload,
    is_typed_tool_error_enabled,
    should_keep_slot_on_parse_error,
)
from core.sse_terminal_contract import EmissionState
from core.stdio_resident.demand_standby_pool import ClaimedSlot
from core.stdio_resident.standby_pool_fsm import ProfileKey
from core.turn_error_outcome import is_early_stop_isolation_enabled
from core.turn_phase_span import (
    TurnPhaseSpan,
    emit_span_finish,
    emit_span_start,
    start_turn_span,
)

_T = TypeVar("_T")


def _turn_model(ctx: TurnContext) -> str:
    return str(getattr(ctx, "target_model", "") or ctx.model)


def log_frame_decision(
    frame: PoolFrame,
    action: PoolAction,
    policy: PoolPolicy | None,
    turn_policy: AgyTurnPolicy,
    logger: logging.Logger,
) -> None:
    if turn_policy.diagnostics_enabled and logger.isEnabledFor(logging.INFO):
        warm = action == "hit_reuse" or (
            action == "retire_respawn" and frame.reason != "delta_frame_oversize"
        )
        warm = warm or (
            action == "fallback"
            and (frame.delta_len > 0 or frame.reason == "delta_frame_oversize")
        )
        fields = decision_telemetry_fields(
            encoded_frame_bytes=frame.encoded_frame_bytes,
            threshold_bytes=(
                min(policy.frame_clamp_bytes, HARD_FRAME_CLAMP_BYTES)
                if policy else None
            ),
            fallback_category=frame.reason if action == "fallback" else None,
            warm_delta_reason=frame.reason if warm else None,
        )
        logger.info("agy_resident_frame_decision %s", fields, extra=fields)


def build_turn_span(
    ctx: TurnContext,
    action: str,
    base_env: Mapping[str, str],
    clock: Callable[[], float],
) -> TurnPhaseSpan:
    req_id = ctx.rid or ctx.turn_id
    span = start_turn_span(
        req_id, _turn_model(ctx), action, bool(ctx.emulate_tools),
        env=base_env, clock=clock,
    )
    emit_span_start(span)
    return span


def wrap_ttft_activity(
    ctx: TurnContext, span: TurnPhaseSpan, clock: Callable[[], float],
) -> TurnContext:
    if not span.enabled:
        return ctx
    prev_cb = ctx.on_activity
    lock = threading.Lock()
    seen = False

    def on_activity(event: Any) -> None:
        nonlocal seen
        with lock:
            if not seen:
                seen = True
                span.record_phase("ttft", (clock() - span.started_mono) * 1000.0)
        if prev_cb is not None:
            prev_cb(event)

    return dataclasses.replace(ctx, on_activity=on_activity)


def _record_cache_read(span: TurnPhaseSpan, usage: object) -> None:
    if not isinstance(usage, Mapping):
        return
    values = cast(Mapping[str, object], usage)
    for key in ("cache_read_tokens", "cached_tokens"):
        value = values.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            span.record_cache_read(value)
            return


def finish_turn_span(
    span: TurnPhaseSpan,
    result: TurnResult | None,
    action: str,
    reason: str,
    clock: Callable[[], float],
) -> None:
    span.action = action
    if result is not None:
        _record_cache_read(span, result.usage)
    span.finish(result.state if result is not None else "fallback", reason, clock())
    emit_span_finish(span)


def active_standby_count() -> int:
    return active_agy_standby_count()


def extract_standby_profile(
    ctx: TurnContext, is_zero_canon: bool, env_dig: str,
) -> ProfileKey | None:
    return agy_standby_profile(
        model=_turn_model(ctx),
        effort=ctx.effort,
        is_zero_canon=is_zero_canon,
        env_digest=env_dig,
        emulate_tools=bool(ctx.emulate_tools),
    )


def maybe_claim_standby(
    ctx: TurnContext,
    is_zero_canon: bool,
    env_dig: str,
    base_env: Mapping[str, str],
) -> ClaimedSlot | None:
    if not is_agy_demand_standby_enabled(env=base_env) or is_aux_zero_tool(
        bool(ctx.emulate_tools)
    ):
        return None
    return claim_agy_standby(
        extract_standby_profile(ctx, is_zero_canon, env_dig), env=base_env,
    )


def evaluate_parse_error_retention(
    *,
    result: TurnResult,
    is_alive: bool,
    owns_slot: bool,
    lane_poisoned: bool,
    clean_boundary: bool,
    base_env: Mapping[str, str],
) -> SlotRetentionVerdict:
    parse_err = is_parse_error_payload(
        {"err": result.err, "error_kind": getattr(result, "error_kind", None)}
    )
    decision = decide_malformed_tool_action(
        EmissionState.NONE if clean_boundary else EmissionState.CONTENT, parse_err,
    )
    ret = should_keep_slot_on_parse_error(
        is_alive=is_alive,
        owns_slot=owns_slot,
        lane_poisoned=lane_poisoned,
        clean_boundary=clean_boundary,
        parse_error=parse_err,
        typed_error_enabled=is_typed_tool_error_enabled(env=base_env),
    )
    if not ret.keep_slot and parse_err:
        return SlotRetentionVerdict(False, f"{ret.reason}:{decision.action}")
    return ret


def admit_with_policy(
    pending_table: PendingAdmissionTable, pool_lock: threading.RLock, *,
    slot_key: str, is_admissible: Callable[[], bool],
    live_counts: Callable[[], tuple[int, int, int]],
    policy: PoolPolicy,
    total_mem_fn: Callable[[], int], free_mem_fn: Callable[[], int],
    create_fn: Callable[[], _T | None], publish_fn: Callable[[_T], bool],
    on_discard: Callable[[_T], None], base_env: Mapping[str, str],
    clock: Callable[[], float] = time.monotonic,
    span: TurnPhaseSpan | None = None,
) -> _T | None:
    if is_unlocked_admit_enabled(env=base_env):
        outcome: AdmissionOutcome[_T] = admit_slot_unlocked(
            pending_table, pool_lock, slot_key, is_admissible, live_counts,
            policy, total_mem_fn, free_mem_fn, create_fn, publish_fn,
            on_discard, clock=clock,
        )
        if span is not None:
            span.record_phase("admit_lock_wait", outcome.lock_wait_ms)
            span.record_phase("slot_prep", outcome.slot_prep_ms)
        return outcome.slot
    wait_start = clock()
    with pool_lock:
        lock_wait_ms = (clock() - wait_start) * 1000.0
        slot_prep_ms = 0.0
        slot: _T | None = None
        if is_admissible():
            live = sum(live_counts())
            if compute_host_budget(policy, total_mem_fn(), free_mem_fn(), live).can_admit:
                prep_start = clock()
                slot = create_fn()
                slot_prep_ms = (clock() - prep_start) * 1000.0
        published = slot is not None and publish_fn(slot)
    if span is not None:
        span.record_phase("admit_lock_wait", lock_wait_ms)
        span.record_phase("slot_prep", slot_prep_ms)
    if slot is not None and not published:
        on_discard(slot)
        return None
    return slot


def new_early_stop_latch() -> EpochEarlyStopLatch:
    """Создаёт изолированный latch ранней остановки для экземпляра пула."""
    return EpochEarlyStopLatch()


def slot_epoch_key(slot_key: str, epoch: int) -> str:
    """Формирует ключ эпохи слота для EpochEarlyStopLatch."""
    return f"{slot_key}:{epoch}"


def is_slot_early_stop_latched(
    latch: EpochEarlyStopLatch,
    slot_key: str,
    epoch: int,
    base_env: Mapping[str, str],
) -> bool:
    """Проверяет, заблокирована ли эпоха слота при включённом флаге изоляции."""
    if not is_early_stop_isolation_enabled(base_env):
        return False
    return latch.is_latched(slot_epoch_key(slot_key, epoch))


def record_slot_early_stop_on_retire(
    latch: EpochEarlyStopLatch,
    slot_key: str,
    epoch: int,
    result: TurnResult,
    base_env: Mapping[str, str],
    logger: logging.Logger,
) -> bool:
    """Фиксирует и выводит эпоху слота только при native_tool_early_stop."""
    if not is_early_stop_isolation_enabled(base_env):
        return False
    if getattr(result, "error_kind", "") != NATIVE_TOOL_EARLY_STOP_ERR:
        return False
    key = slot_epoch_key(slot_key, epoch)
    latched = latch.record_early_stop(key)
    latch.retire_epoch(key)
    logger.info(
        "early_stop_latch_recorded epoch_key=%s latched=%s reason=%s",
        key,
        latched,
        NATIVE_TOOL_EARLY_STOP_ERR,
    )
    return latched
