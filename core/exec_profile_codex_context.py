"""Подготовка контекста и кадров хода Codex без зависимости от драйвера."""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import json
import os
from collections import ChainMap
from collections.abc import Mapping
from typing import Any, cast

from core.codex_zero_canon_slim import enrich_zero_canon_thread_params
from core.exec_profile_codex_wire import is_server_exec_plan
from core.exec_profile_types import ExecPlan
from core.stdio_resident.codex_commentary_policy import (
    COMMENTARY_NO_STOP_DIRECTIVE,
    read_commentary_mode,
    select_commentary_tracker,
)
from core.stdio_resident.codex_fast_flag_store import read_live_fast_flag
from core.stdio_resident.codex_protocol_fsm import EffectKind, EventKind, ProtocolEvent, ProtocolPhase, ProtocolState
from core.stdio_resident.codex_reasoning_summary import enrich_reasoning_summary_params
from core.stdio_resident.codex_service_tier import effective_env_for_service_tier, enrich_service_tier_params
from core.stdio_resident.codex_std_home import is_codex_usage_frame_guard_enabled
from core.stdio_resident.codex_tool_suppression import (
    SUPPRESSION_BASE_INSTRUCTIONS,
    build_codex_suppression_config,
    resolve_suppression_developer_instructions,
)
from core.subbridge_zero_canon import is_zero_canon_profile
from core.zc_admission import TurnProofRecorder, build_thread_params, build_turn_params


def _mapping(value: object) -> dict[str, Any] | None:
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def verify_codex_clean_home(ctx: Mapping[str, Any]) -> bool:
    raw = ctx.get("zero_canon_root")
    if not (isinstance(raw, str) and raw.strip()):
        cwd = ctx.get("cwd")
        raw = cwd if isinstance(cwd, str) and os.path.basename(cwd.rstrip("/\\")).startswith("zc-") else ""
    p = raw.strip().rstrip("/\\")
    name = os.path.basename(p)
    if not p or not name.startswith("zc-") or name == "zc-codex-empty-cwd":
        return False
    leaf = os.path.join(os.path.realpath(os.path.dirname(p)), name)
    cdir = os.path.join(leaf, ".codex")
    cfg, auth = os.path.join(cdir, "config.toml"), os.path.join(cdir, "auth.json")
    return (os.path.isdir(leaf) and not os.path.islink(leaf) and os.path.isdir(cdir) and not os.path.islink(cdir)
            and os.path.isfile(cfg) and not os.path.islink(cfg) and not os.path.islink(auth))



def _bind_turn_slot(driver: Any, handle: Any, usage_guard_enabled: bool | None) -> Any:
    """Восстанавливает привязку состояния процесса при передаче между потоками."""
    if (bound := driver._lookup_handle_state(handle)) is not None:
        driver._tls.ctx = bound
    elif handle is not None:
        current = getattr(driver._tls, "ctx", None)
        if current is None or current.bound_handle is not handle:
            slot_type = cast(Any, type(driver._ctx()))
            driver._tls.ctx = slot_type(state=ProtocolState())
    driver._last_turn_state = None
    slot = driver._ctx()
    slot.last_turn_proof = None
    slot.turn_proof = None
    slot.commentary_tracker = None
    slot.usage_guard_enabled = is_codex_usage_frame_guard_enabled() if usage_guard_enabled is None else usage_guard_enabled
    return slot


def _zero_canon(ctx: Mapping[str, Any], fallback: bool = False) -> bool:
    """Fail-closed: Zero-Canon не понижается ни fallback-ом, ни флагом ctx, ни профилем."""
    profile = ctx.get("review_profile")
    profile_zc = is_zero_canon_profile(profile) if isinstance(profile, str) and profile.strip() else False
    return bool(fallback) or profile_zc or bool(ctx.get("zero_canon", False))


def _desired_suppress_tools(ctx: Mapping[str, Any], zc: bool, *, fallback: bool = False) -> bool:
    if zc:
        return True
    if is_server_exec_plan(ctx.get("exec_plan")):
        return False
    raw = ctx.get("suppress_builtin_tools", fallback)
    return raw is True


def _thread_event(ctx: Mapping[str, Any], zc: bool) -> ProtocolEvent:
    ctx_env = _mapping(ctx.get("env"))
    eff_env = effective_env_for_service_tier(ctx_env)
    flag_state = read_live_fast_flag(eff_env)
    params = enrich_zero_canon_thread_params(build_thread_params(ctx, zc), zc, env=ctx_env)
    params = enrich_service_tier_params(params, explicit=ctx.get("service_tier"), env=eff_env, flag_state=flag_state)
    plan = ctx.get("exec_plan")
    params["exec_plan"] = plan if (is_server_exec_plan(plan) and not zc) else None
    suppress = _desired_suppress_tools(ctx, zc)
    params["suppress_tools"] = suppress
    if suppress and not zc and not is_server_exec_plan(plan):
        # При явном service tier в eff_env остаются только ключи tier.
        if eff_env is not None:
            eff_env = ChainMap(dict(eff_env), os.environ)
        suppression_cfg = build_codex_suppression_config(eff_env)
        params["config"] = suppression_cfg
        params["suppression_config"] = suppression_cfg
        _ = params.setdefault("base_instructions", SUPPRESSION_BASE_INSTRUCTIONS)
        _ = params.setdefault("developer_instructions", resolve_suppression_developer_instructions())
    if is_server_exec_plan(plan) and not zc and isinstance(plan, ExecPlan):
        params["cwd"] = plan.canonical_cwd or params.get("cwd")
    return ProtocolEvent(EventKind.START_THREAD, params, flag_state=flag_state)


def prepare_codex_v2_turn(
    driver: Any, handle: Any, turn_context: Any, timeout_s: float, usage_guard_enabled: bool | None = None,
) -> bool:
    """Готовит новый тред для серверного исполнения, сохраняя Standard и ZC."""
    slot = _bind_turn_slot(driver, handle, usage_guard_enabled)
    ctx = _mapping(turn_context) or {}
    zc = _zero_canon(ctx)
    desired_suppress = _desired_suppress_tools(ctx, zc)
    server_exec = is_server_exec_plan(ctx.get("exec_plan"))
    state = driver._state
    if state.phase is ProtocolPhase.IDLE:
        return False
    if (not server_exec and not is_server_exec_plan(state.exec_plan)
            and not zc and not state.zero_canon and state.thread_id is not None):
        suppressed = bool(state.suppress_tools)
        # Новый thread/start не отменяет запреты из стартового argv процесса.
        if suppressed and not desired_suppress:
            return False
        allow_inst = bool(desired_suppress and not zc and not is_server_exec_plan(ctx.get("exec_plan")))
        override_inst = ctx.get("developer_instructions")
        override_without_directive = (
            isinstance(override_inst, str) and bool(override_inst)
            and COMMENTARY_NO_STOP_DIRECTIVE not in override_inst
        )
        desired_enforce = bool(allow_inst and read_commentary_mode() == "enforce")
        prompt_drifted = bool(
            suppressed and desired_suppress
            and not override_without_directive
            and getattr(state, "developer_instructions_enforce", False) != desired_enforce
        )
        if suppressed == desired_suppress and not ctx.get("new_thread") and not prompt_drifted:
            return True
    try:
        effects = driver._apply(_thread_event(ctx, zc))
        if driver._state.phase is ProtocolPhase.FAILED:
            return False
        driver._send_effects(handle, effects)
        ok = bool(driver._await_phase(handle, ProtocolPhase.THREAD_READY, timeout_s))
        if zc and ok:
            rec = TurnProofRecorder(handshake_acked=slot.handshake_acked, clean_home_verified=verify_codex_clean_home(ctx))
            rec.record_thread(driver._state.thread_id or "", driver._state.epoch)
            slot.turn_proof = rec
        return ok
    except Exception:
        return False


def encode_codex_v2_turn(driver: Any, prompt: str, turn_context: Mapping[str, Any] | None) -> bytes:
    """Передаёт серверный план в turn/start, не меняя клиентское исполнение."""
    from core.stdio_resident.inline_image_wire import codex_turn_image_parts
    if driver._state.thread_id is None:
        raise ValueError("codex_v2_missing_server_thread_id")
    driver._last_turn_state = None
    slot = driver._ctx()
    slot.last_turn_proof = None
    ctx = dict(turn_context or {})
    zc = _zero_canon(ctx, driver._state.zero_canon)
    eff_env = effective_env_for_service_tier(_mapping(ctx.get("env")))
    flag_state = read_live_fast_flag(eff_env)
    params = enrich_service_tier_params(
        build_turn_params(prompt, ctx, zc), explicit=ctx.get("service_tier"),
        fallback_model=driver._state.requested_model, env=eff_env, flag_state=flag_state,
    )
    # Инцидент req_1b4dea97c6091a1f: без `summary` app-server не стримит reasoning-сводки,
    # ход без полезных чанков рвётся по first_progress/idle (Vibe 720s, мост 840s).
    params = enrich_reasoning_summary_params(params, explicit=ctx.get("reasoning_summary"))
    image_parts = codex_turn_image_parts(ctx.get("images"), ctx.get("turn_sandbox"))
    if image_parts:
        params["input"] = [{"type": "text", "text": prompt}, *image_parts]
    plan = ctx.get("exec_plan")
    params["exec_plan"] = plan if (is_server_exec_plan(plan) and not zc) else None
    # Сохраняем форму события для старых состояний без поля suppress_tools и без явной политики.
    previous = getattr(driver._state, "suppress_tools", None)
    if previous is not None or zc or is_server_exec_plan(plan) or "suppress_builtin_tools" in ctx:
        params["suppress_tools"] = _desired_suppress_tools(ctx, zc, fallback=bool(previous))
    tracker = select_commentary_tracker(
        slot.commentary_tracker, is_continuation=bool(ctx.get("_commentary_continuation"))
    )
    effects = driver._apply(ProtocolEvent(
        EventKind.START_TURN, params, flag_state=flag_state, track_commentary=tracker is not None,
    ))
    if (rec := slot.turn_proof) is not None:
        rec.turn_epoch = driver._state.epoch
    frame = next((effect.payload for effect in effects if effect.kind is EffectKind.SEND_FRAME), None)
    if frame is None or driver._state.phase is ProtocolPhase.FAILED:
        raise RuntimeError(driver._state.error_code or "resident_protocol_failed")
    slot.commentary_tracker = tracker
    return (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
