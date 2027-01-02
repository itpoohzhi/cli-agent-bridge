"""Thread-safe resident runtime orchestrating single-flight locks, pool, and FSM."""
from __future__ import annotations
# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false
import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, cast
from core.attachment_contract import AttachmentError
from core.exec_profile_cwd import CwdCheckInput, inspect_exec_cwd
from core.exec_profile_host import ExecProfileService
from core.exec_profile_sessions import ExecTurnLease
from core.exec_profile_types import ExecPlan
from core.p12_hub_cancel_seam import bind_resident_slot_pgid
from core.request_retry_resident import EmptyResultDiagAccumulator, check_empty_terminal
from core.resident_canonical import _fail_if
from core.resident_history import ResidentHistoryTracker, build_assistant_transcript_item, plan_history_transition
from core.resident_identity import (
    ResidentAuthError as ResidentAuthError,
    ResidentRequestError as ResidentRequestError,
    register_dsh_fallback_post_turn_anchor,
)
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.session_plane.zc_env_guard import is_zero_canon_keyed_resident_enabled
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.disconnect_guard import tick_keepalive_or_raise
from core.stdio_resident.process_pool import ResidentProcessPool, SlotLeaseTimeoutError
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_poll_slice import assert_child_alive, resolve_keepalive_interval_s
from core.stdio_resident.runtime_types import PreDispatchResidentError as PreDispatchResidentError, ResidentCancelledError as ResidentCancelledError, ResidentStreamError as ResidentStreamError, ResidentTurnOptions as ResidentTurnOptions, ResourceLimitError as ResourceLimitError, _LockEntry, _TurnState
from core.stdio_resident.runtime_wire import build_turn_deadlines, cancel_driver_turn, prepare_runtime_spec, stream_driver_turn, teardown_driver_turn
from core.stdio_resident.types import SlotAffinityKey, SlotBinding
from core.stdio_resident.zero_canon_router import ZeroCanonIsolation, zero_canon_isolation
from core.subbridge_zero_canon import is_zero_canon_profile
_LOGGER = logging.getLogger(__name__)
def _binding_of(item: Any) -> SlotBinding | None:
    return SlotBinding(item.slot_id, item.generation) if item else None
def maybe_run_codex_standby_hook(*args: Any) -> None:
    """Compat-слот pre-turn хука: ленивый делегат Codex standby (без top-level импорта провайдера)."""
    from core.stdio_resident.codex_standby_adapter import maybe_run_codex_standby_hook as impl
    impl(*args)
def _is_keyed_zc(envelope: ResidentTurnEnvelope) -> bool:
    """Keyed Zero-Canon: ZC-профиль + неэфемерная идентичность + kill-switch ON (иначе 100% legacy)."""
    return all((is_zero_canon_profile(envelope.review_profile), not envelope.identity.ephemeral, is_zero_canon_keyed_resident_enabled()))
class ResidentBridgeRuntime:
    """Single-flight session runtime over ResidentProcessPool and ResidentHistoryTracker."""
    def __init__(self, pool: ResidentProcessPool, driver: Any, config: StdioPoolConfig | None = None, *, clock: Callable[[], float] | None = None, pre_turn_hook: Callable[..., object] | None = None) -> None:
        cfg = config or cast(StdioPoolConfig, getattr(pool, "_config"))
        self._pool: ResidentProcessPool = pool
        self._driver: Any = driver
        self._config: StdioPoolConfig = cfg
        self._clock: Callable[[], float] | None = clock
        self._pre_turn_hook: Callable[..., object] | None = pre_turn_hook
        self._cap: int = max(cfg.max_slots * 4, 16)
        self._tracker: ResidentHistoryTracker = ResidentHistoryTracker(max_entries=self._cap)
        self._session_locks: dict[str, _LockEntry] = {}
        self._locks_mutex: threading.Lock = threading.Lock()
    @contextmanager
    def session_barrier(self, session_key: str) -> Generator[None]:
        """Acquire and refcount a per-session lock."""
        with self._locks_mutex:
            entry = self._session_locks.setdefault(session_key, _LockEntry())
            entry.waiters += 1
        try:
            with entry.lock:
                yield
        finally:
            self._drop_waiter(session_key, entry)
    def execute_turn(self, envelope: ResidentTurnEnvelope, options: ResidentTurnOptions) -> Iterator[DecodedChunk]:
        """Execute one turn under bounded single-flight lock with atomic slot lifecycle."""
        _fail_if(bool(options.cancel_event and options.cancel_event.is_set()), ResidentCancelledError("resident turn cancelled"))
        _fail_if(all((not str(envelope.identity.principal_hash or "").strip(), bool(options.require_auth))), ResidentAuthError(401, "auth_required"))
        with self._admit_turn(envelope) as (current, session_key), zero_canon_isolation(self._driver, current.review_profile, keyed_slot_id=session_key, persist=_is_keyed_zc(current)) as iso:
            yield from self._run_isolated_turn(current, session_key, iso, options)
    def _run_isolated_turn(self, current: ResidentTurnEnvelope, session_key: str, iso: ZeroCanonIsolation, options: ResidentTurnOptions) -> Iterator[DecodedChunk]:
        exec_plan = getattr(current, "exec_plan", None)
        server_exec = bool(exec_plan is not None and exec_plan.execution_mode == "server")
        keyed_zc = bool(iso.persist)
        if not server_exec and (hook := self._resolve_pre_turn_hook()):
            _ = hook(self._driver, current, iso, options)
        from core.stdio_resident.request_lane import route_request_lane
        lane = route_request_lane(current, session_key, self._tracker.get(session_key))
        current, session_key = lane.envelope, lane.session_key
        committed, plan, affinity_key, eph = self._plan_and_reset_stale(current, session_key)
        argv, cwd, spawn_env = prepare_runtime_spec(self._driver, current, options.argv_builder(), iso)
        os.chmod(sandbox := tempfile.mkdtemp(prefix="turn-"), 0o700)
        turn_ctx = {**dict(options.extra_turn_context if options.extra_turn_context else {}), "turn_sandbox": sandbox, "cwd": cwd, "review_profile": current.review_profile, "zero_canon_root": iso.root, "keyed_zero_canon": keyed_zc, "request_lane": lane.lane}
        opts = replace(options, extra_turn_context=turn_ctx)
        slot_eph = server_exec or eph or (bool(iso.active) and not keyed_zc)
        slot: Any = None
        try:
            if server_exec:
                lease, svc = turn_ctx.get("_exec_lease"), turn_ctx.get("_exec_service")
                if not isinstance(lease, ExecTurnLease) or not isinstance(svc, ExecProfileService) or lease.plan != exec_plan or not svc.revalidate_lease(lease):
                    raise PreDispatchResidentError("exec_profile_forbidden", 403)
                assert exec_plan is not None
                self._check_exec_cwd(exec_plan, svc)
                turn_ctx["exec_plan"], cwd = exec_plan, exec_plan.canonical_cwd or cwd
            slot, plan = self._acquire_checked_slot(current, committed, affinity_key, (slot_eph, argv, cwd, spawn_env), iso.root if keyed_zc else None)
            turn_ctx["new_thread"] = bool(plan.logical_context_reset)
            _ = bind_resident_slot_pgid(slot.handle, turn_ctx)
            state = _TurnState(current, opts, session_key, slot, plan, any((slot_eph, not getattr(current.rpc, "runnable", False))))
            yield from self._stream_and_commit_turn(state)
        finally:
            if isinstance(options.extra_turn_context, dict) and "_committed_slot" in turn_ctx:
                options.extra_turn_context["_committed_slot"] = turn_ctx["_committed_slot"]
            shutil.rmtree(sandbox, ignore_errors=True)
            if keyed_zc and slot is None and iso.root:
                self._discard_unbound_zc_home(iso.root)
    def _resolve_pre_turn_hook(self) -> Callable[..., object] | None:
        """Pre-turn хук `(driver, envelope, iso, options)`: callback рантайма -> capability драйвера -> compat-слот модуля."""
        return self._pre_turn_hook or getattr(self._driver, "pre_turn_standby_hook", None) or maybe_run_codex_standby_hook
    @staticmethod
    def _check_exec_cwd(plan: ExecPlan, svc: ExecProfileService) -> None:
        snap = svc.load_snapshot()
        grant = next((g for g in snap.grants.values() if g.grant_id == plan.grant_id), None)
        roots = grant.allowed_cwd_roots if grant else ()
        check = CwdCheckInput(plan.effective_profile, plan.canonical_cwd, roots, snap.sensitive_roots)
        facts = inspect_exec_cwd(check, keep_dir_fd=False)
        restricted = plan.effective_profile in ("ro", "coder") or bool(roots)
        if not facts.valid or (restricted and not facts.inside_allowed_roots) or facts.canonical_cwd != plan.canonical_cwd:
            raise PreDispatchResidentError(facts.error_code or "invalid_exec_cwd", 400)
    def _discard_unbound_zc_home(self, root: str) -> None:
        if callable(discard := getattr(self._pool, "discard_unbound_zc_home", None)):
            _ = discard(root)
    @contextmanager
    def _admit_turn(self, envelope: ResidentTurnEnvelope) -> Generator[tuple[ResidentTurnEnvelope, str]]:
        session_key = envelope.identity.scoped_session_id
        entry: _LockEntry | None = None
        stale: SlotBinding | None = None
        with self._locks_mutex:
            if not envelope.identity.ephemeral:
                if existing := self._session_locks.get(session_key):
                    entry = existing
                    entry.waiters += 1
                elif len(self._session_locks) >= self._cap:
                    envelope = envelope.with_ephemeral_identity("admission_cap")
                    stale = _binding_of(self._tracker.invalidate(session_key))
                else:
                    entry = self._session_locks[session_key] = _LockEntry(waiters=1)
        self._close_binding(stale)
        if not entry:
            yield envelope, envelope.identity.scoped_session_id
        else:
            try:
                with entry.lock:
                    self._tracker.pin(session_key)
                    try:
                        yield envelope, session_key
                    finally:
                        self._tracker.unpin(session_key)
            finally:
                self._drop_waiter(session_key, entry)
    def _drop_waiter(self, session_key: str, entry: _LockEntry) -> None:
        with self._locks_mutex:
            entry.waiters -= 1
            if all((not entry.waiters, not bool({id(self._session_locks.get(session_key))} - {id(entry)}))):
                _ = self._session_locks.pop(session_key, None)
    def _plan_and_reset_stale(self, envelope: ResidentTurnEnvelope, session_key: str) -> tuple[Any, Any, SlotAffinityKey, bool]:
        affinity_key = envelope.affinity_key()
        committed = self._tracker.get(session_key)
        slot_bound = self._pool.idle_binding(affinity_key)
        plan = plan_history_transition(committed, envelope, slot_bound)
        eph = any((envelope.identity.ephemeral, plan.ephemeral_slot, bool(envelope.images)))
        if plan.requires_slot_reset:
            self._close_binding(c_bind := _binding_of(committed))
            if bool({slot_bound} - {c_bind}):
                self._close_binding(slot_bound)
            _ = self._tracker.invalidate(session_key)
            committed, plan = None, plan_history_transition(None, envelope, None)
        return committed, plan, affinity_key, eph
    def _acquire_checked_slot(self, envelope: ResidentTurnEnvelope, committed: Any, affinity_key: SlotAffinityKey, spawn_cfg: tuple[bool, list[str], str, dict[str, str] | None], zc_home_root: str | None = None) -> tuple[Any, Any]:
        ephemeral, argv, cwd, spawn_env = spawn_cfg
        non_committable = any((ephemeral, not (bool(envelope.rpc.runnable) if envelope.rpc else False)))
        chosen: tuple[Any, Any] | None = None
        for attempt in range(2):
            slot = self._acquire_slot(affinity_key, non_committable, (argv, cwd, spawn_env), zc_home_root)
            plan = plan_history_transition(committed, envelope, SlotBinding(slot.slot_id, slot.handle.generation))
            if all((plan.requires_slot_reset, bool(slot.handle.generation))):
                _ = self._pool.release(slot.slot_id, cancel=True, lease_id=slot.lease_id)
                _fail_if(attempt == 1, PreDispatchResidentError())
                continue
            if not slot.handle.is_alive():
                _ = self._pool.release(slot.slot_id, cancel=True, lease_id=slot.lease_id)
                _ = self._tracker.invalidate(envelope.identity.scoped_session_id)
                _fail_if(True, PreDispatchResidentError("resident_process_not_alive"))
            chosen = (slot, plan)
            break
        _fail_if(not chosen, PreDispatchResidentError())
        return cast(tuple[Any, Any], chosen)
    def _acquire_slot(self, affinity_key: SlotAffinityKey, non_committable: bool, spec: tuple[list[str], str, dict[str, str] | None], zc_home_root: str | None = None) -> Any:
        argv, cwd, spawn_env = spec
        try:
            return self._pool.acquire(affinity_key, lambda: list(argv), cwd, spawn_env, is_ephemeral=non_committable, **({"zc_home_root": zc_home_root} if zc_home_root else {}))
        except SlotLeaseTimeoutError as exc:
            raise PreDispatchResidentError("slot_wait_queue_full" if "slot_wait_queue_full" in str(exc) else "slot_lease_timeout", 503) from exc
    def _stream_and_commit_turn(self, state: _TurnState) -> Iterator[DecodedChunk]:
        parts: list[str] = []
        tool_calls: list[dict[str, object]] = []
        lease = (state.options.extra_turn_context or {}).get("_exec_lease")
        byte_count, has_semantics, diag = 0, False, EmptyResultDiagAccumulator(model=str(getattr(state.envelope, "model", "") or ""))
        last_ka_ref = [time.monotonic()]
        try:
            for decoded in self._driver_chunks(state, last_ka_ref):
                has_semantics |= bool(decoded.text or decoded.tool_calls)
                diag.observe(decoded)
                state.dispatched = any((state.dispatched, bool(getattr(decoded, "dispatched", False))))
                if isinstance(lease, ExecTurnLease) and (lease.cancelled or lease.revoked):
                    raise ResidentCancelledError("exec_lease_revoked")
                text, encoded = self._encoded_chunk(decoded, bool(state.options.max_output_bytes))
                parts.append(text)
                tool_calls.extend(cast(list[dict[str, object]], tc) if isinstance(tc := getattr(decoded, "tool_calls", None), list) else ())
                byte_count += encoded
                _fail_if(bool(state.options.max_output_bytes) and byte_count > state.options.max_output_bytes, ResourceLimitError("output_limit_exceeded"))
                _fail_if(bool(state.options.cancel_event and state.options.cancel_event.is_set()), ResidentCancelledError("resident turn cancelled"))
                last_ka_ref[0] = self._tick_keepalive(state.options.keepalive, last_ka_ref[0])
                if all((decoded.is_terminal, not decoded.error)):
                    check_empty_terminal(state.options.extra_turn_context, has_semantics, diag=diag.snapshot())
                    self._commit_terminal(state, "".join(parts), tool_calls or None)
                yield decoded
        except BaseException as exc:
            if isinstance(lease, ExecTurnLease) and lease.possible_effect_reached:
                lease.mark_unknown()
            if not isinstance(exc, Exception) or isinstance(exc, (AttachmentError, ResidentCancelledError, ResourceLimitError, ResidentStreamError, PreDispatchResidentError)):
                raise
            _fail_if(not state.dispatched and not (isinstance(lease, ExecTurnLease) and lease.possible_effect_reached), PreDispatchResidentError("resident_dispatch_failed"))
            raise
        finally:
            self._cleanup_turn(state)
    def _commit_terminal(self, state: _TurnState, text: str, tool_calls: list[dict[str, object]] | None = None) -> None:
        if state.options.terminal_validator:
            state.options.terminal_validator(text)
        item = build_assistant_transcript_item(text, tool_calls)
        self._register_dsh_fallback_anchor(state, text, tool_calls)
        leave_s = float(getattr(self._config, "leave_timeout_s", 2.0))
        try:
            teardown_driver_turn(self._driver, state.slot.handle, state.options.extra_turn_context, leave_s)
        except ResidentStreamError as exc:
            self._evict_after_failed_teardown(state, exc)
            return
        state.slot_released = self._pool.release(state.slot.slot_id, success=True, lease_id=state.slot.lease_id)
        _fail_if(not state.slot_released, PreDispatchResidentError("lease_lost_before_release"))
        state.released_gen = cast(int, state.slot.handle.generation)
        if all((not state.non_committable, state.plan.next_state)):
            binding = SlotBinding(state.slot.slot_id, state.released_gen)
            state.evicted = [b for _, b in self._tracker.commit(state.session_key, state.plan, binding, item)]
            self._close_all(state.evicted)
            state.evicted.clear()
            if isinstance(ctx := state.options.extra_turn_context, dict):
                ctx["_committed_slot"] = (state.session_key, binding)
                if isinstance(sink := ctx.get("_committed_slot_sink"), list):
                    cast(list[Any], sink).append((state.session_key, binding))
        else:
            self._close_binding(_binding_of(self._tracker.invalidate(state.session_key)))
        if isinstance(lease := (state.options.extra_turn_context or {}).get("_exec_lease"), ExecTurnLease):
            lease.mark_completed()
        state.committed_ok = True
    def _register_dsh_fallback_anchor(self, state: _TurnState, text: str, tool_calls: list[dict[str, object]] | None) -> None:
        """Register the DSH-fallback continuity anchor now that a real reply exists (clean commit)."""
        ctx = state.options.extra_turn_context
        anchor = ctx.get("_dsh_fallback_anchor") if isinstance(ctx, dict) else None
        if not isinstance(anchor, dict):
            return
        try:
            register_dsh_fallback_post_turn_anchor(
                str(anchor.get("principal_hash") or ""), str(anchor.get("model") or ""), str(anchor.get("cwd") or ""),
                anchor.get("messages"), text, str(anchor.get("chain") or ""), tool_calls=tool_calls,
            )
        except Exception:
            _LOGGER.debug("dsh_fallback_anchor_register_failed", exc_info=True)
    def _evict_after_failed_teardown(self, state: _TurnState, exc: Exception) -> None:
        """Turn already produced its terminal: evict the slot but keep the user's response."""
        _LOGGER.warning("resident_turn_teardown_failed_after_terminal: %s; evicting slot", exc)
        state.slot_released = self._pool.release(state.slot.slot_id, cancel=True, lease_id=state.slot.lease_id)
        if isinstance(gen := state.slot.handle.generation, int):
            state.released_gen = gen
        self._close_binding(_binding_of(self._tracker.invalidate(state.session_key)))
        if isinstance(lease := (state.options.extra_turn_context or {}).get("_exec_lease"), ExecTurnLease):
            lease.mark_completed()
        state.committed_ok = True
    def rebind_assistant_item(self, session_key: str, binding: SlotBinding, item: Any) -> bool:
        return self._tracker.rebind_assistant_item(session_key, binding, item)
    def _cleanup_turn(self, state: _TurnState) -> None:
        try:
            if not state.slot_released:
                if state.dispatched:
                    cancel_driver_turn(self._driver, state.slot.handle, state.options.extra_turn_context)
                _ = self._pool.release(state.slot.slot_id, cancel=True, lease_id=state.slot.lease_id)
                self._close_binding(SlotBinding(state.slot.slot_id, gen) if (gen := state.slot.handle.generation) else None)
            elif all((not state.committed_ok, isinstance(state.released_gen, int))):
                _ = self._pool.close_if_idle(state.slot.slot_id, cast(int, state.released_gen))
        except Exception:
            _LOGGER.exception("resident slot cleanup failed")
        if not state.committed_ok:
            try:
                self._close_binding(_binding_of(self._tracker.invalidate(state.session_key)))
                self._close_all(state.evicted)
            except Exception:
                _LOGGER.exception("resident history cleanup failed")
    def _driver_chunks(self, state: _TurnState, last_ka_ref: list[float] | None = None) -> Iterator[DecodedChunk]:
        assert_child_alive(state.slot.handle)
        extra = state.options.extra_turn_context
        ctx: dict[str, Any] = {
            "plan": state.plan, "history_plan": state.plan, "cancel_event": state.options.cancel_event,
            "extra_turn_context": extra, "prompt": state.plan.prompt_to_send, "keepalive": state.options.keepalive,
            "last_ka_ref": last_ka_ref,
            "timeouts": (float(getattr(self._config, "handshake_timeout_s", 10.0)), float(getattr(self._config, "idle_timeout_s", 30.0))),
            "deadlines": build_turn_deadlines(self._config, extra if extra else {}), "mcp_config": self._config,
        }
        def mark_dispatched() -> None:
            state.dispatched = True
            if isinstance(extra, dict):
                extra["_post_dispatch_live"] = True
                extra["_child_alive_fn"] = (alive_fn := getattr(state.slot.handle, "is_alive", None))
                gate = extra.get("_sse_header_gate")
                mark_fn = getattr(gate, "mark_post_dispatch_live", None)
                if callable(mark_fn):
                    _ = mark_fn(alive_fn)
        return stream_driver_turn(self._driver, state.slot.handle, state.envelope, ctx, mark_dispatched)
    @staticmethod
    def _tick_keepalive(cb: Callable[[], bool] | None, last_hb: float) -> float:
        return tick_keepalive_or_raise(cb, time.monotonic(), last_hb, resolve_keepalive_interval_s())
    @staticmethod
    def _encoded_chunk(decoded: DecodedChunk, include_reasoning: bool = False) -> tuple[str, int]:
        text = str(decoded.text) if decoded.text else ""
        try:
            reasoning = (getattr(decoded, "reasoning", "") or "") if include_reasoning else ""
            return text, len(text.encode("utf-8")) + len(reasoning.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ResidentStreamError("invalid_upstream_encoding") from exc
    def _close_binding(self, binding: SlotBinding | None) -> None:
        if binding:
            _ = self._pool.close_if_idle(binding.slot_id, binding.generation)
    def _close_all(self, bindings: list[SlotBinding]) -> None:
        for binding in bindings:
            self._close_binding(binding)
