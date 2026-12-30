"""Подготовка контекста и кадров хода Codex без зависимости от драйвера."""
# pyright: reportAny=false, reportExplicitAny=false
from __future__ import annotations
import json
import logging
import os
from collections import ChainMap
from collections.abc import Mapping
from typing import Any, cast

from core.codex_zero_canon_slim import enrich_zero_canon_thread_params
from core.exec_profile_codex_wire import is_server_exec_plan
from core.exec_profile_types import ExecPlan
from core.stdio_resident.codex_commentary_policy import COMMENTARY_NO_STOP_DIRECTIVE, read_commentary_mode, select_commentary_tracker
from core.stdio_resident.codex_fast_flag_store import read_live_fast_flag
from core.stdio_resident.codex_mcp_wire import (
    NativeMcpTurnPlan, native_mcp_instruction_pair, native_mcp_policy_digest, redact_mcp_config, resolve_native_mcp_turn,
)
from core.stdio_resident.codex_protocol_fsm import EffectKind, EventKind, ProtocolEvent, ProtocolPhase, ProtocolState
from core.stdio_resident.codex_reasoning_summary import enrich_reasoning_summary_params
from core.stdio_resident.codex_service_tier import effective_env_for_service_tier, enrich_service_tier_params
from core.stdio_resident.codex_std_home import is_codex_usage_frame_guard_enabled
from core.stdio_resident.codex_system_policy import (
    can_reuse_codex_policy, compose_codex_instructions, compute_codex_policy_fp, read_native_system_flag, strip_leading_system_block,
)
from core.stdio_resident.codex_tool_suppression import (
    SUPPRESSION_BASE_INSTRUCTIONS, build_codex_suppression_config, resolve_suppression_developer_instructions,
)
from core.subbridge_zero_canon import is_zero_canon_profile
from core.zc_admission import TurnProofRecorder, build_thread_params, build_turn_params
logger = logging.getLogger(__name__)

def _mapping(value: object) -> dict[str, Any] | None:
    return cast(dict[str, Any], value) if isinstance(value, dict) else None

def _mcp_env(ctx: Mapping[str, Any]) -> Mapping[str, str] | None:
    return ChainMap(dict(ctx_env), os.environ) if (ctx_env := _mapping(ctx.get("env"))) is not None else None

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

def _set_pinned_policy(slot: Any, driver: Any, promoted: bool | None, expected_fp: str = "", mcp_plan: NativeMcpTurnPlan | None = None) -> None:
    if hasattr(slot, "__dict__"):
        slot.pinned_caller_promoted, slot.pinned_expected_fp, slot.pinned_mcp_plan = promoted, expected_fp, mcp_plan
    elif (tls := getattr(driver, "_tls", None)) is not None:
        tls._pinned_policy = None if promoted is None else (slot, promoted, expected_fp, mcp_plan)

def _read_pinned_policy(slot: Any, driver: Any = None) -> tuple[bool, str, NativeMcpTurnPlan | None] | None:
    if hasattr(slot, "__dict__") and (pinned := getattr(slot, "pinned_caller_promoted", None)) is not None:
        return bool(pinned), str(getattr(slot, "pinned_expected_fp", "")), getattr(slot, "pinned_mcp_plan", None)
    pair = getattr(getattr(driver, "_tls", None), "_pinned_policy", None)
    return (bool(pair[1]), str(pair[2]), pair[3]) if isinstance(pair, tuple) and len(pair) == 4 and pair[0] is slot else None

def _bind_turn_slot(driver: Any, handle: Any, usage_guard_enabled: bool | None) -> Any:
    """Восстанавливает привязку состояния процесса при передаче между потоками."""
    if (bound := driver._lookup_handle_state(handle)) is not None:
        driver._tls.ctx = bound
    elif handle is not None:
        current = getattr(driver._tls, "ctx", None)
        if current is None or current.bound_handle is not handle:
            driver._tls.ctx = cast(Any, type(driver._ctx()))(state=ProtocolState())
    driver._last_turn_state = None
    slot = driver._ctx()
    slot.last_turn_proof = slot.turn_proof = slot.commentary_tracker = None
    _set_pinned_policy(slot, driver, None)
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
    return False if is_server_exec_plan(ctx.get("exec_plan")) else ctx.get("suppress_builtin_tools", fallback) is True

def _suppression_env(env: Mapping[str, str] | None) -> Mapping[str, str] | None:
    # При явном service tier в eff_env остаются только ключи tier.
    return ChainMap(dict(env), os.environ) if env is not None else None

def _resolve_suppression_bundle(
    ctx: Mapping[str, Any], params: Mapping[str, Any], eff_env: Mapping[str, str] | None,
    native_enabled: bool | None = None, mcp_plan: NativeMcpTurnPlan | None = None,
) -> tuple[bool, Any, Any, str, bool]:
    """Вычисляет эффективные инструкции и их отпечаток без изменения контекста."""
    native_enabled = read_native_system_flag(eff_env) if native_enabled is None else native_enabled
    caller_system = raw if isinstance(raw := ctx.get("codex_caller_system"), str) else ""
    override_dev = params.get("developer_instructions") if "developer_instructions" in params else ctx.get("developer_instructions")
    has_override = ("developer_instructions" in params) or (isinstance(override_dev, str) and bool(override_dev.strip()))
    caller_promoted = bool(native_enabled and not has_override and caller_system.strip())
    active_mcp = mcp_plan.policy if (mcp_plan is not None and mcp_plan.requested) else None
    if active_mcp is not None:
        base_supp, gateway_dev = native_mcp_instruction_pair()
        mcp_fp = native_mcp_policy_digest(active_mcp)
        if has_override and isinstance(override_dev, str) and gateway_dev not in override_dev:
            override_dev = f"{gateway_dev}\n\n{override_dev.strip()}"
    else:
        base_supp, gateway_dev, mcp_fp = SUPPRESSION_BASE_INSTRUCTIONS, resolve_suppression_developer_instructions(), ""
    dev_enforce = bool(not has_override and COMMENTARY_NO_STOP_DIRECTIVE in gateway_dev)
    base_default, dev_default = compose_codex_instructions(
        base_suppression=base_supp, dev_suppression=gateway_dev, caller_system=caller_system, native_enabled=caller_promoted)
    base_inst, dev_inst = params.get("base_instructions", base_default), (override_dev if has_override else dev_default)
    policy_fp = compute_codex_policy_fp(
        base_instructions=base_inst if isinstance(base_inst, str) else None,
        developer_instructions=dev_inst if isinstance(dev_inst, str) else None,
        suppress_tools=True, zero_canon=False, native_enabled=caller_promoted, mcp_policy_fp=mcp_fp,
    )
    return caller_promoted, base_inst, dev_inst, policy_fp, dev_enforce

def _thread_event_and_policy(ctx: Mapping[str, Any], zc: bool, native_enabled: bool | None = None,
                             mcp_result: tuple[NativeMcpTurnPlan, Mapping[str, Any] | None] | None = None) -> tuple[ProtocolEvent, str, bool]:
    ctx_env = _mapping(ctx.get("env"))
    eff_env = effective_env_for_service_tier(ctx_env)
    flag_state = read_live_fast_flag(eff_env)
    params = enrich_zero_canon_thread_params(build_thread_params(ctx, zc), zc, env=ctx_env)
    params = enrich_service_tier_params(params, explicit=ctx.get("service_tier"), env=eff_env, flag_state=flag_state)
    plan = ctx.get("exec_plan")
    params["exec_plan"] = plan if (is_server_exec_plan(plan) and not zc) else None
    params["suppress_tools"] = suppress = _desired_suppress_tools(ctx, zc)
    policy_fp, caller_promoted = "", False
    if suppress and not zc and not is_server_exec_plan(plan):
        eff_env = _suppression_env(eff_env)
        mcp_plan, mcp_cfg = mcp_result if mcp_result is not None else resolve_native_mcp_turn(
            _mcp_env(ctx), suppress_tools=True, zero_canon=False, server_plan=False)
        params["config"] = params["suppression_config"] = build_codex_suppression_config(
            eff_env, native_mcp_enabled=(mcp_cfg is not None))
        caller_promoted, base_inst, dev_inst, policy_fp, dev_enforce = _resolve_suppression_bundle(
            ctx, params, eff_env, native_enabled, mcp_plan=mcp_plan)
        params["base_instructions"], params["developer_instructions"] = base_inst, dev_inst
        params["native_system_enabled"], params["developer_instructions_enforce"] = caller_promoted, dev_enforce
        params["native_mcp_plan"] = mcp_plan
        if mcp_cfg is not None:
            cfg = dict(params["config"])
            cfg["mcp_servers"] = mcp_cfg
            params["config"] = cfg
            logger.debug("codex_mcp_attached: %s", redact_mcp_config(cfg))
    if is_server_exec_plan(plan) and not zc and isinstance(plan, ExecPlan):
        params["cwd"] = plan.canonical_cwd or params.get("cwd")
    return ProtocolEvent(EventKind.START_THREAD, params, flag_state=flag_state), policy_fp, caller_promoted

def _thread_event(ctx: Mapping[str, Any], zc: bool) -> ProtocolEvent:
    return _thread_event_and_policy(ctx, zc)[0]

def _can_reuse_standard_thread(
    state: Any, ctx: Mapping[str, Any], suppressed: bool, desired_suppress: bool, desired_fp: str,
    *, thread_native_promoted: bool = False, native_enabled: bool | None = None, desired_mcp_fp: str = "",
) -> bool:
    override_inst = ctx.get("developer_instructions")
    override_without_directive = isinstance(override_inst, str) and bool(override_inst) and COMMENTARY_NO_STOP_DIRECTIVE not in override_inst
    prompt_drifted = bool(suppressed and desired_suppress and not desired_mcp_fp and not override_without_directive  # его отслеживает policy_fp
                          and getattr(state, "developer_instructions_enforce", False) != (not override_inst and read_commentary_mode() == "enforce"))
    if override_without_directive and native_enabled is None:
        native_enabled = read_native_system_flag(_suppression_env(effective_env_for_service_tier(_mapping(ctx.get("env")))))
    state_mcp_fp = native_mcp_policy_digest(getattr(getattr(state, "native_mcp", None), "thread_policy", None))
    return can_reuse_codex_policy(
        explicit_new_thread=bool(ctx.get("new_thread")), state_suppress_tools=suppressed, desired_suppress_tools=desired_suppress,
        state_policy_fp=str(getattr(state, "policy_fp", "") or ""), desired_policy_fp=desired_fp,
        state_mcp_policy_fp=state_mcp_fp, desired_mcp_policy_fp=desired_mcp_fp,
        override_without_directive=override_without_directive, native_enabled=bool(native_enabled),
        thread_native_promoted=thread_native_promoted,
    ) and not prompt_drifted

def _start_and_await_thread(
    driver: Any, handle: Any, slot: Any, event: ProtocolEvent, ctx: Mapping[str, Any], zc: bool, timeout_s: float,
) -> bool:
    effects = driver._apply(event)
    if driver._state.phase is ProtocolPhase.FAILED:
        return False
    driver._send_effects(handle, effects)
    ok = bool(driver._await_phase(handle, ProtocolPhase.THREAD_READY, timeout_s))
    if zc and ok:
        rec = TurnProofRecorder(handshake_acked=slot.handshake_acked, clean_home_verified=verify_codex_clean_home(ctx))
        rec.record_thread(driver._state.thread_id or "", driver._state.epoch)
        slot.turn_proof = rec
    return ok

def prepare_codex_v2_turn(
    driver: Any, handle: Any, turn_context: Any, timeout_s: float, usage_guard_enabled: bool | None = None,
) -> bool:
    """Готовит новый тред для серверного исполнения, сохраняя Standard и ZC."""
    slot = _bind_turn_slot(driver, handle, usage_guard_enabled)
    ctx = _mapping(turn_context) or {}
    zc, server_exec = _zero_canon(ctx), is_server_exec_plan(ctx.get("exec_plan"))
    desired_suppress, state = _desired_suppress_tools(ctx, zc), driver._state
    if state.phase is ProtocolPhase.IDLE:
        return False
    pin_eligible = desired_suppress and not zc and not server_exec
    event, desired_fp, caller_promoted, native = None, "", False, None
    try:
        mcp_result = resolve_native_mcp_turn(_mcp_env(ctx), suppress_tools=desired_suppress, zero_canon=zc, server_plan=server_exec)
        mcp_plan = mcp_result[0]
        if (not server_exec and not is_server_exec_plan(state.exec_plan)
                and not zc and not state.zero_canon and state.thread_id is not None):
            suppressed = bool(state.suppress_tools)
            # Новый thread/start не отменяет запреты из стартового argv процесса.
            if suppressed and not desired_suppress:
                return False
            if suppressed and desired_suppress:
                # При drift отправляем именно событие, по которому вычислен отпечаток.
                native = read_native_system_flag(_suppression_env(effective_env_for_service_tier(_mapping(ctx.get("env")))))
                event, desired_fp, caller_promoted = _thread_event_and_policy(ctx, zc, native, mcp_result=mcp_result)
            if _can_reuse_standard_thread(
                state, ctx, suppressed, desired_suppress, desired_fp, native_enabled=native,
                thread_native_promoted=bool(getattr(state, "native_promoted", False)),
                desired_mcp_fp=native_mcp_policy_digest(mcp_plan.policy if (pin_eligible and mcp_plan.requested) else None)):
                if pin_eligible:
                    _set_pinned_policy(slot, driver, caller_promoted, desired_fp, mcp_plan)
                return True
        if event is None:
            event, desired_fp, caller_promoted = _thread_event_and_policy(ctx, zc, mcp_result=mcp_result)
        ok = _start_and_await_thread(driver, handle, slot, event, ctx, zc, timeout_s)
        if ok and pin_eligible:
            _set_pinned_policy(slot, driver, caller_promoted, desired_fp, mcp_plan)
        return ok
    except Exception:
        return False

def _effective_turn_prompt(
    driver_state: Any, slot: Any, prompt: str, ctx: Mapping[str, Any],
    zc: bool, eff_env: Mapping[str, str] | None, *, driver: Any = None, mcp_plan: NativeMcpTurnPlan | None = None,
) -> str:
    pinned = _read_pinned_policy(slot, driver)
    _set_pinned_policy(slot, driver, None)
    caller_system = ctx.get("codex_caller_system")
    if (ctx.get("_commentary_continuation") or zc or is_server_exec_plan(ctx.get("exec_plan"))
            or not getattr(driver_state, "suppress_tools", False) or not isinstance(caller_system, str) or not caller_system.strip()):
        return prompt
    if pinned is None:
        if mcp_plan is None:
            mcp_plan = resolve_native_mcp_turn(_mcp_env(ctx), suppress_tools=True, zero_canon=False, server_plan=False)[0]
        bundle = _resolve_suppression_bundle(ctx, build_thread_params(ctx, zc), _suppression_env(eff_env), mcp_plan=mcp_plan)
        caller_promoted, expected_fp = bundle[0], bundle[3]
    else:
        caller_promoted, expected_fp, _ = pinned
    if not caller_promoted:
        return prompt
    if getattr(driver_state, "policy_fp", "") == expected_fp:
        return strip_leading_system_block(prompt, caller_system)
    return fallback if isinstance(fallback := ctx.get("_full_prompt_fallback"), str) else prompt

def encode_codex_v2_turn(driver: Any, prompt: str, turn_context: Mapping[str, Any] | None) -> bytes:
    """Передаёт серверный план в turn/start, не меняя клиентское исполнение."""
    from core.stdio_resident.inline_image_wire import codex_turn_image_parts
    if driver._state.thread_id is None:
        raise ValueError("codex_v2_missing_server_thread_id")
    slot = driver._ctx()
    driver._last_turn_state = slot.last_turn_proof = None
    ctx = dict(turn_context or {})
    zc = _zero_canon(ctx, driver._state.zero_canon)
    eff_env = effective_env_for_service_tier(_mapping(ctx.get("env")))
    flag_state = read_live_fast_flag(eff_env)
    plan, previous = ctx.get("exec_plan"), getattr(driver._state, "suppress_tools", None)
    pinned = _read_pinned_policy(slot, driver)
    mcp_plan = pinned[2] if pinned is not None else (resolve_native_mcp_turn(
        _mcp_env(ctx), suppress_tools=bool(previous or ctx.get("suppress_builtin_tools")), zero_canon=zc,
        server_plan=is_server_exec_plan(plan))[0] if (not zc and not is_server_exec_plan(plan)) else None)
    eff_prompt = _effective_turn_prompt(driver._state, slot, prompt, ctx, zc, eff_env, driver=driver, mcp_plan=mcp_plan)
    params = enrich_service_tier_params(build_turn_params(eff_prompt, ctx, zc), explicit=ctx.get("service_tier"),
                                        fallback_model=driver._state.requested_model, env=eff_env, flag_state=flag_state)
    # Инцидент req_1b4dea97c6091a1f: без `summary` app-server не стримит reasoning-сводки,
    # ход без полезных чанков рвётся по first_progress/idle (Vibe 720s, мост 840s).
    params = enrich_reasoning_summary_params(params, explicit=ctx.get("reasoning_summary"))
    if image_parts := codex_turn_image_parts(ctx.get("images"), ctx.get("turn_sandbox")):
        params["input"] = [{"type": "text", "text": eff_prompt}, *image_parts]
    params["exec_plan"] = plan if (is_server_exec_plan(plan) and not zc) else None
    if mcp_plan is not None:
        params["native_mcp_plan"] = mcp_plan
    # Сохраняем форму события для старых состояний без поля suppress_tools и без явной политики.
    if previous is not None or zc or is_server_exec_plan(plan) or "suppress_builtin_tools" in ctx:
        params["suppress_tools"] = _desired_suppress_tools(ctx, zc, fallback=bool(previous))
    tracker = select_commentary_tracker(slot.commentary_tracker, is_continuation=bool(ctx.get("_commentary_continuation")))
    effects = driver._apply(ProtocolEvent(EventKind.START_TURN, params, flag_state=flag_state, track_commentary=tracker is not None))
    if (rec := slot.turn_proof) is not None:
        rec.turn_epoch = driver._state.epoch
    frame = next((effect.payload for effect in effects if effect.kind is EffectKind.SEND_FRAME), None)
    if frame is None or driver._state.phase is ProtocolPhase.FAILED:
        raise RuntimeError(driver._state.error_code or "resident_protocol_failed")
    slot.commentary_tracker = tracker
    return (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
