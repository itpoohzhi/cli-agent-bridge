"""Фабрика создания резидентных слотов AGY с admission и demand-standby."""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast, runtime_checkable

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_reap import env_digest, xdg_env
from adapters.stdio_drivers.agy_pool_reasoning import SlotReasoningState, snapshot_preexisting_dbs
from adapters.stdio_drivers.agy_pool_session import extract_spawn_print_timeout_s
from adapters.stdio_drivers.agy_stream_transport import SubprocessWorkerTransport, TransportFactory, WorkerTransport
from adapters.stdio_drivers.agy_demand_standby_adapter import build_agy_profile_key
from core.agy_resident_home import PoolPolicy, ResidentAffinityKey, ResidentHomeError, ResidentHomeStore
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext
from core.seatbelt_cwd_guard import SANDBOX_EXEC_BIN, load_seatbelt_deny_cwd_write_enabled
from core.stdio_resident.standby_pool_fsm import ProfileKey

_LOG = logging.getLogger(__name__)
__all__ = (
    "PressureAdmissionRegistry", "SlotCreateOutcome", "SlotCreateRequest",
    "SlotFactoryDeps", "StandbyRuntime", "create_agy_slot", "policy_digest_of",
)

@runtime_checkable
class StandbyRuntime(Protocol):
    """Структурный контракт demand-driven warm standby рантайма."""
    def claim(self, profile_key: ProfileKey, accel: object, *, session_key: str, policy_digest: str) -> object: ...
    def submit_demand(self, profile_key: ProfileKey, accel: object, *, policy_digest: str) -> object: ...
    def release_claimed(self, slot_id: str, *, success: bool = True) -> None: ...

@runtime_checkable
class PressureAdmissionRegistry(Protocol):
    """Структурный контракт реестра резервирования RSS под давлением памяти."""
    def try_reserve(
        self, *, kind: Literal["foreground", "standby"], reserve_mb: int, observed_rss_mb: int,
        total_host_mb: int, free_mem_pct: int, policy: PoolPolicy,
    ) -> object: ...
    def release(self, reservation_id: str) -> object: ...

@dataclass(frozen=True, slots=True)
class SlotFactoryDeps:
    """Неизменяемые зависимости фабрики слотов AGY."""
    home_store: ResidentHomeStore
    driver: AgyStreamJsonDriver
    base_env: Mapping[str, str]
    source_home: Path
    transport_factory: TransportFactory | None
    clock: Callable[[], float]
    standby_runtime: StandbyRuntime | None = None
    admission: PressureAdmissionRegistry | None = None
    launcher_path: str = "agy"
    on_reap_pending: Callable[[], None] | None = None
    pool_policy: PoolPolicy | None = None
    on_prewrite_ms: Callable[[float], None] | None = None
    snapshot_dbs_fn: Callable[[SlotReasoningState], object] | None = None

@dataclass(frozen=True, slots=True)
class SlotCreateRequest:
    """Параметры запроса на создание резидентного слота AGY."""
    key: ResidentAffinityKey
    ctx: TurnContext
    gen: int
    fingerprint: str
    required_s: int
    turn_policy: AgyTurnPolicy
    total_mem_mb: int
    free_mem_pct: int
    observed_rss_mb: int

@dataclass(frozen=True, slots=True)
class SlotCreateOutcome:
    """Результат успешного создания или захвата из standby резидентного слота."""
    home_dir: Path
    transport: WorkerTransport
    reasoning_state: SlotReasoningState
    spawn_timeout_s: int
    spawn_cwd: str
    spawn_env_digest: str
    created_at: float
    standby_hit: bool
    admission_reservation_id: str | None
    prep_home_ms: float
    spawn_ms: float
    policy_digest: str
    claimed_slot_id: str | None = None

def policy_digest_of(policy: AgyTurnPolicy) -> str:
    """Возвращает дайджест политики хода либо пустую строку на legacy-контракте."""
    fn = getattr(policy, "policy_digest", None)
    return str(fn()) if callable(fn) else ""

def _accel_flag(accel: object, name: str) -> bool:
    return bool(getattr(accel, name, False)) if accel is not None else False

def _session_key(key: ResidentAffinityKey) -> str:
    raw = getattr(key, "session_key", None)
    return raw if isinstance(raw, str) and raw else key.canonical_key()

def _argv_digest(argv: Sequence[str]) -> str:
    return hashlib.sha256(json.dumps(list(argv), separators=(",", ":")).encode("utf-8")).hexdigest()[:16]

def _isolation_tag(*, emulate_no_attachments: bool, seatbelt_active: bool) -> str:
    base = "emulate_no_attachments" if emulate_no_attachments else "off"
    if not seatbelt_active:
        return base
    return "seatbelt_ro_cwd" if base == "off" else f"{base}+seatbelt_ro_cwd"

def _build_argv_safe(deps: SlotFactoryDeps, opts: dict[str, object]) -> list[str] | None:
    try:
        return deps.driver.build_argv([deps.launcher_path], opts)
    except (ValueError, RuntimeError) as exc:
        logging.getLogger(__name__).warning("seatbelt_or_argv_refused err=%s", type(exc).__name__)
        return None

def _extract_reservation(raw: object) -> tuple[bool, str | None]:
    if raw is None or raw is False:
        return False, None
    if isinstance(raw, str):
        return (True, raw) if raw else (False, None)
    if getattr(raw, "admitted", True) is False:
        return False, None
    rid = getattr(raw, "reservation_id", None)
    rid = getattr(raw, "id", None) if rid is None else rid
    return True, rid if isinstance(rid, str) and rid else None

def _safe_remove_home(store: ResidentHomeStore, home_dir: Path) -> None:
    try:
        store.remove_slot_home(home_dir)
    except (ResidentHomeError, OSError):
        _LOG.warning("agy_slot_factory_home_cleanup_failed")

def _safe_release(admission: PressureAdmissionRegistry | None, reservation_id: str | None) -> None:
    if admission is None or not reservation_id:
        return
    try:
        admission.release(reservation_id)
    except Exception:
        _LOG.warning("agy_slot_factory_admission_release_failed")

def _extract_slot_id(raw: object) -> str | None:
    slot_id = getattr(raw, "slot_id", None)
    return slot_id if isinstance(slot_id, str) and slot_id else None

def _extract_claimed(
    raw: object, fallback_home: Path,
) -> tuple[WorkerTransport, Path, frozenset[str] | None, bool, str | None] | None:
    if raw is None:
        return None
    payload = getattr(raw, "payload", None)
    transport = getattr(raw, "transport", None) or (getattr(payload, "transport", payload if hasattr(payload, "write_frame") else None) if payload is not None else None)
    transport = raw if transport is None and hasattr(raw, "write_frame") else transport
    if transport is None:
        return None
    home = getattr(raw, "home_dir", None) or (getattr(payload, "home_dir", None) if payload is not None else None)
    raw_dbs = getattr(raw, "preexisting_dbs", None)
    if raw_dbs is None and payload is not None:
        raw_dbs = getattr(payload, "preexisting_dbs", None)
    preexisting_dbs = cast("frozenset[str]", raw_dbs) if isinstance(raw_dbs, frozenset) else None
    raw_failed = getattr(raw, "snapshot_failed", None)
    if raw_failed is None and payload is not None:
        raw_failed = getattr(payload, "snapshot_failed", None)
    snapshot_failed = raw_failed is True
    return (
        cast("WorkerTransport", transport),
        home if isinstance(home, Path) else (Path(home) if isinstance(home, str) and home else fallback_home),
        preexisting_dbs,
        snapshot_failed,
        _extract_slot_id(raw),
    )

def _fail_cleanup(deps: SlotFactoryDeps, home_dir: Path, res_id: str | None, *, reap_pending: bool) -> None:
    if not reap_pending:
        _safe_remove_home(deps.home_store, home_dir)
    _safe_release(deps.admission, res_id)
    if reap_pending and deps.on_reap_pending is not None:
        deps.on_reap_pending()

def _submit_demand_safe(runtime: StandbyRuntime, pk: ProfileKey, accel: object, pol_digest: str) -> None:
    fn = getattr(runtime, "submit_demand", None)
    if callable(fn):
        try:
            fn(pk, accel, policy_digest=pol_digest)
        except Exception as exc:
            _LOG.warning("agy_slot_factory_demand_submit_failed err=%s", type(exc).__name__)

def _register_spec_safe(deps: SlotFactoryDeps, req: SlotCreateRequest, pk: ProfileKey, argv: list[str]) -> None:
    reg = getattr(deps.standby_runtime, "register_spec", None)
    if callable(reg):
        try:
            reg(pk, key=req.key, argv=argv, env_base=deps.base_env, fwd_env=req.ctx.fwd_env or {}, cwd=req.ctx.cwd, gen=req.gen)
        except Exception:
            _LOG.warning("AGY standby spec registration failed", exc_info=True)

def _claim_or_spawn(
    deps: SlotFactoryDeps, req: SlotCreateRequest, home_dir: Path, argv: list[str],
    pk: ProfileKey | None, accel: object, pol_digest: str,
) -> tuple[WorkerTransport, Path, SlotReasoningState, bool, str | None]:
    # Захват из тёплого standby (если включён), иначе холодный спавн.
    if pk is not None and deps.standby_runtime is not None:
        from logging import getLogger as _get_logger

        raw = deps.standby_runtime.claim(pk, accel, session_key=_session_key(req.key), policy_digest=pol_digest)
        claimed = _extract_claimed(raw, home_dir) if raw is not None else None
        if claimed is not None:
            transport, target_home, preexisting_dbs, snapshot_failed, claimed_slot_id = claimed
            if hasattr(raw, "slot_id") and not (isinstance(claimed_slot_id, str) and claimed_slot_id):
                _get_logger(__name__).warning("agy_slot_factory_claimed_missing_slot_id")
            if target_home != home_dir:
                _safe_remove_home(deps.home_store, home_dir)
            return (
                transport,
                target_home,
                SlotReasoningState(home_dir=target_home, preexisting_dbs=preexisting_dbs, snapshot_failed=snapshot_failed),
                True,
                claimed_slot_id,
            )
        raw_sid = getattr(raw, "slot_id", None)
        if isinstance(raw_sid, str) and raw_sid:
            try:
                deps.standby_runtime.release_claimed(raw_sid, success=False)
            except Exception as exc:
                _get_logger(__name__).warning("agy_slot_factory_release_claimed_failed error=%s", type(exc).__name__)
        elif raw is not None and hasattr(raw, "slot_id"):
            _get_logger(__name__).warning("agy_slot_factory_invalid_claim_slot_id")
    state = SlotReasoningState(home_dir=home_dir)
    env = deps.driver.build_env({**deps.base_env, **(req.ctx.fwd_env or {}), **xdg_env(home_dir)})
    t_pre = deps.clock()
    (deps.snapshot_dbs_fn or snapshot_preexisting_dbs)(state)
    if deps.on_prewrite_ms is not None:
        deps.on_prewrite_ms(max(0.0, (deps.clock() - t_pre) * 1000.0))
    transport = (deps.transport_factory or SubprocessWorkerTransport)(argv, env, req.ctx.cwd or None)
    return transport, home_dir, state, False, None

def create_agy_slot(deps: SlotFactoryDeps, req: SlotCreateRequest) -> SlotCreateOutcome | None:
    """Создаёт холодный либо захватывает тёплый слот AGY с гарантированной очисткой при сбое."""
    accel: object = getattr(req.turn_policy, "accel", None)
    pol_digest, res_id = policy_digest_of(req.turn_policy), None
    if _accel_flag(accel, "pressure_admission_enabled") and deps.admission is not None:
        pool_policy = deps.pool_policy or PoolPolicy()
        allowed, res_id = _extract_reservation(deps.admission.try_reserve(kind="foreground", reserve_mb=pool_policy.max_rss_mb, observed_rss_mb=req.observed_rss_mb, total_host_mb=req.total_mem_mb, free_mem_pct=req.free_mem_pct, policy=pool_policy))
        if not allowed:
            return None
    t0 = deps.clock()
    try:
        home_dir = deps.home_store.prepare_slot_home(req.key, req.gen, deps.source_home)
    except (ResidentHomeError, OSError):
        _safe_release(deps.admission, res_id)
        return None
    prep_ms = max(0.0, (deps.clock() - t0) * 1000.0)
    seatbelt_opt = load_seatbelt_deny_cwd_write_enabled(env=deps.base_env)
    if seatbelt_opt is None:  # fail-closed: невалидный флаг не отключает Seatbelt молча
        logging.getLogger(__name__).warning("seatbelt_config_invalid_refusing_slot")
        _fail_cleanup(deps, home_dir, res_id, reap_pending=False)
        return None
    emulate_iso, has_att = _accel_flag(accel, "emulate_isolation_enabled"), bool(getattr(req.ctx, "images", None))
    opts: dict[str, object] = {"model": req.ctx.target_model or req.ctx.model, "effort": req.ctx.effort, "safety_cap_s": req.required_s, "emulate_isolation_enabled": emulate_iso, "emulate_tools": req.ctx.emulate_tools, "has_attachments": has_att, "zero_canon": bool(getattr(req.ctx, "zero_canon", False)), "seatbelt_deny_cwd_write_enabled": seatbelt_opt, "cwd": req.ctx.cwd}
    argv = _build_argv_safe(deps, opts)
    spawn_timeout_s = extract_spawn_print_timeout_s(argv, req.required_s) if argv is not None else None
    if argv is None or spawn_timeout_s is None:
        _fail_cleanup(deps, home_dir, res_id, reap_pending=False)
        return None
    seatbelt_active = bool(argv and argv[0] == SANDBOX_EXEC_BIN)  # по факту итогового argv, а не по намерению
    iso_tag = _isolation_tag(emulate_no_attachments=bool(emulate_iso and req.ctx.emulate_tools and not has_att), seatbelt_active=seatbelt_active)
    fwd_digest, use_standby = env_digest(req.ctx.fwd_env), _accel_flag(accel, "demand_standby_enabled") and deps.standby_runtime is not None
    pk = build_agy_profile_key(model=req.key.model, effort=req.key.effort, owner_hash=req.key.owner_hash, cwd=req.ctx.cwd, home_dir=str(deps.source_home), isolation_mode=iso_tag, has_attachments=has_att, env_digest=fwd_digest, argv_digest=_argv_digest(argv), policy_digest=pol_digest, review_profile=req.key.profile_tag) if use_standby else None
    if pk is not None:
        _register_spec_safe(deps, req, pk, argv)
    t_spawn = deps.clock()
    try:
        transport, target_home, state, hit, claimed_slot_id = _claim_or_spawn(deps, req, home_dir, argv, pk, accel, pol_digest)
    except (OSError, RuntimeError) as exc:
        _fail_cleanup(deps, home_dir, res_id, reap_pending=isinstance(exc, RuntimeError))
        return None
    if not hit and use_standby and deps.standby_runtime is not None and pk is not None:
        _submit_demand_safe(deps.standby_runtime, pk, accel, pol_digest)
    now = deps.clock()
    return SlotCreateOutcome(target_home, transport, state, spawn_timeout_s, req.ctx.cwd, fwd_digest, now, hit, res_id, prep_ms, max(0.0, (now - t_spawn) * 1000.0), pol_digest, claimed_slot_id=claimed_slot_id)
