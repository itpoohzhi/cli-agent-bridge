from __future__ import annotations  # noqa: E402

"""Thread-safe lifecycle management for resident stdio processes."""

import asyncio  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from collections.abc import Callable, Iterable, Mapping  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from pathlib import Path  # noqa: E402

from core.session_plane.zc_env_guard import cleanup_zc_slot_home, record_zc_slot_owner, is_zero_canon_keyed_resident_enabled  # noqa: E402
from core.stdio_resident.config import StdioPoolConfig  # noqa: E402
from core.stdio_resident.pool_tier_policy import (  # noqa: E402
    is_stdio_pool_model_tier_protection_enabled, plan_tier_eviction,
)
from core.sizing_reservation import get_default_ledger  # noqa: E402
from core.stdio_resident.process_io import ResidentProcessHandle, StdioProcessTerminated, _sizing_limits  # noqa: E402
from core.stdio_resident.process_reaper import (  # noqa: E402
    extract_handle_pgid, get_pgid_rss_bytes, is_pgid_alive, join_maintenance_thread, terminate_entries,
)
from core.stdio_resident.slot_mcp_gateway import close_slot_mcp_gateway  # noqa: E402
from core.stdio_resident.types import (  # noqa: E402
    SlotAffinityKey, SlotBinding, SlotEffect, SlotEvent, SlotState, step_slot_fsm,
)
from core.turn_dispatch import active_attempt_sizing  # noqa: E402
_LOGGER = logging.getLogger(__name__)

class SlotLeaseTimeoutError(Exception):
    """Raised when no resident-process slot becomes available in time."""


class PoolClosedError(Exception):
    """Raised when a lease is requested from a closed process pool."""


@dataclass
class _SlotEntry:
    """Mutable state owned by one process-pool slot.

    Attributes:
        rss_evict_pending: Помечает арендованный слот на обязательный teardown
            при следующем успешном release() после превышения max_rss_bytes.
    """

    slot_id: str
    affinity_key: SlotAffinityKey
    handle: ResidentProcessHandle
    state: SlotState
    last_used_mono: float
    lease_id: str | None = None
    is_ephemeral: bool = False
    dead: bool = False
    rss_evict_pending: bool = False
    zc_home_root: str | None = None
    sizing_lease: object = None
    lock: threading.RLock = field(default_factory=threading.RLock)


class ResidentProcessPool:
    """Allocate reusable subprocesses while enforcing bounded capacity."""

    _join_maintenance = staticmethod(join_maintenance_thread)

    def __init__(self, config: StdioPoolConfig | None = None) -> None:
        self._config: StdioPoolConfig = config or StdioPoolConfig.from_env()
        self._lock: threading.RLock = threading.RLock()
        self._cv: threading.Condition = threading.Condition(self._lock)
        self._slots: dict[str, _SlotEntry] = {}
        self._closing_slot_ids: set[str] = set()
        self._closed: bool = False
        self._stop_event: threading.Event = threading.Event()
        self._maint_thread: threading.Thread | None = None
        self._last_rss_check_mono: float | None = None
        self._waiters: int = 0

    def _wait_queue_limit(self) -> int:
        """Лимит ожидающих `acquire`: `config.max_wait_queue` либо `2 * max_slots` под keyed-флагом; 0 — без лимита."""
        explicit = int(getattr(self._config, "max_wait_queue", 0) or 0)
        if explicit > 0:
            return explicit
        return 2 * self._config.max_slots if is_zero_canon_keyed_resident_enabled() else 0

    def _wait_for_slot(self, wait_s: float, has_dead: bool) -> None:
        """Ждёт освобождения слота под `_cv`; переполнение очереди ожидания → `slot_wait_queue_full`."""
        limit = self._wait_queue_limit()
        if limit and self._waiters >= limit:
            raise SlotLeaseTimeoutError("slot_wait_queue_full")
        self._waiters += 1
        try:
            woken = self._cv.wait(timeout=wait_s)
        finally:
            self._waiters -= 1
        if not woken and not has_dead:
            raise SlotLeaseTimeoutError("timed out waiting for a resident process slot")

    def acquire(
        self, affinity_key: SlotAffinityKey, argv_builder: Callable[[], list[str]], cwd: str,
        env: Mapping[str, str] | None = None, is_ephemeral: bool = False,
        zc_home_root: str | None = None, *, sizing_decision: object = None,
    ) -> _SlotEntry:
        """Lease a live affinity-matched process or create one within capacity.

        `zc_home_root` — keyed Zero-Canon HOME, чей срок жизни равен сроку жизни слота (чистится при teardown).
        """
        decision = active_attempt_sizing.get() if sizing_decision is None else sizing_decision
        deadline = time.monotonic() + self._config.lease_wait_s
        with self._cv:
            if self._closed:
                raise PoolClosedError("resident process pool is closed")
            _ = self.start_maintenance()
            while True:
                if self._closed:
                    raise PoolClosedError("resident process pool is closed")
                self._reap_quarantined_slots()
                self._remove_dead_ready_slots()
                if not is_ephemeral:
                    reusable = self._find_reusable(affinity_key)
                    if reusable is not None:
                        if self._is_sizing_compatible(reusable, decision):
                            self._lease(reusable)
                            return reusable
                        self._close_slot(reusable, self._config.cancel_grace_s)
                        continue
                if self._try_make_room(affinity_key, is_ephemeral):
                    return self._spawn_and_lease(affinity_key, argv_builder, cwd, env, is_ephemeral, zc_home_root, sizing_decision=decision)
                remaining_s = deadline - time.monotonic()
                if remaining_s <= 0.0:
                    raise SlotLeaseTimeoutError("timed out waiting for a resident process slot")
                has_dead = any(e.dead for e in self._slots.values())
                wait_s = min(remaining_s, 0.05) if has_dead else remaining_s
                self._wait_for_slot(wait_s, has_dead)

    def release(
        self, slot_id: str, success: bool = True, cancel: bool = False, lease_id: str | None = None,
    ) -> bool:
        """Return a successful lease or destroy an unsafe process."""
        teardown_entry: _SlotEntry | None = None
        end_ev: SlotEvent | None = None
        with self._cv:
            entry = self._slots.get(slot_id)
            if entry is None or (entry.lease_id is None and not (cancel and lease_id is None)):
                return False
            if lease_id is not None and entry.lease_id != lease_id:
                return False
            entry.lease_id = None
            if cancel or not success:
                start_ev = SlotEvent.CancelRequested if cancel else SlotEvent.WriteError
                end_ev = SlotEvent.CancelConfirmed if cancel else SlotEvent.TeardownDone
                _ = self._transition(entry, start_ev)
                self._detach_for_teardown(entry)
                teardown_entry = entry
            elif entry.rss_evict_pending:
                _ = self._transition(entry, SlotEvent.Shutdown)
                self._detach_for_teardown(entry)
                teardown_entry = entry
            else:
                effects = self._transition(entry, SlotEvent.TurnTerminal)
                if SlotEffect.AdvanceGeneration in effects:
                    _ = entry.handle.advance_generation()
                now = time.monotonic()
                entry.last_used_mono = now
                expired = now - entry.handle.created_at_mono > self._config.ttl_s
                if entry.is_ephemeral or entry.state is not SlotState.READY or expired:
                    if entry.state is SlotState.READY:
                        ev = SlotEvent.TtlExpired if expired else SlotEvent.Shutdown
                        _ = self._transition(entry, ev)
                    self._detach_for_teardown(entry)
                    teardown_entry = entry
                else:
                    self._cv.notify_all()
                    return True
        try:
            self._finish_teardown(teardown_entry, self._config.cancel_grace_s)
        finally:
            with self._cv:
                if end_ev is not None:
                    _ = self._transition(teardown_entry, end_ev)
                self._cv.notify_all()
        return True

    def start_maintenance(self) -> bool:
        """Запустить фоновый daemon-поток обслуживания пула при enabled=True.

        Возвращает True, если поток запущен этим вызовом, и False если запуск
        пропущен (пул выключен, закрыт, остановлен или поток уже жив).
        """
        if not self._config.enabled:
            return False
        with self._cv:
            if self._closed or self._stop_event.is_set():
                return False
            if self._maint_thread is not None and self._maint_thread.is_alive():
                return False
            thread = threading.Thread(target=self._maintenance_loop, name="stdio-resident-maintenance", daemon=True)
            self._maint_thread = thread
            thread.start()
            return True

    async def drain_and_shutdown(self, timeout_s: float | None = None) -> None:
        """Close idle slots, wait for active leases up to timeout, then shut down."""
        grace_s = max(0.0, self._config.shutdown_timeout_s if timeout_s is None else timeout_s)
        deadline = time.monotonic() + grace_s
        idle_entries: list[_SlotEntry] = []
        already_empty = False
        with self._cv:
            self._stop_event.set()
            thread = self._maint_thread
            if self._closed and not self._slots:
                already_empty = True
            else:
                self._closed = True
                for entry in list(self._slots.values()):
                    if entry.dead:
                        continue
                    if entry.state is SlotState.READY:
                        _ = self._transition(entry, SlotEvent.Drain)
                        _ = self._slots.pop(entry.slot_id, None)
                        idle_entries.append(entry)
                    elif entry.lease_id is not None:
                        _ = self._transition(entry, SlotEvent.Drain)
                self._cv.notify_all()
        if already_empty:
            await asyncio.to_thread(self._join_maintenance, thread, grace_s, _LOGGER)
            return
        err: Exception | None = None
        try:
            if idle_entries:
                idle_err = await asyncio.to_thread(self._terminate_victims, idle_entries, min(grace_s, self._config.cancel_grace_s))
                if err is None:
                    err = idle_err
            while time.monotonic() < deadline:
                with self._cv:
                    if not any(e.lease_id is not None for e in self._slots.values()):
                        break
                await asyncio.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
            final_thread, remaining_entries = self._collect_all_for_shutdown()
            if final_thread is not None:
                thread = final_thread
            if remaining_entries:
                rem_err = await asyncio.to_thread(self._terminate_victims, remaining_entries, grace_s)
                if err is None:
                    err = rem_err
        finally:
            await asyncio.to_thread(self._join_maintenance, thread, grace_s, _LOGGER)
        if err is not None:
            raise err

    def _collect_all_for_shutdown(self) -> tuple[threading.Thread | None, list[_SlotEntry]]:
        """Пометить пул закрытым под _cv и забрать поток обслуживания и все слоты."""
        entries: list[_SlotEntry] = []
        with self._cv:
            self._stop_event.set()
            thread = self._maint_thread
            if not (self._closed and not self._slots):
                self._closed = True
                entries = list(self._slots.values())
                for entry in entries:
                    entry.lease_id = None
                    _ = self._transition(entry, SlotEvent.Shutdown)
                self._slots.clear()
                self._cv.notify_all()
        return thread, entries

    def shutdown(self, timeout_s: float | None = None) -> None:
        """Close the pool and terminate every child process."""
        grace_s = max(0.0, self._config.shutdown_timeout_s if timeout_s is None else timeout_s)
        thread, entries = self._collect_all_for_shutdown()
        err: Exception | None = None
        try:
            if entries:
                err = self._terminate_victims(entries, grace_s)
        finally:
            self._join_maintenance(thread, grace_s, _LOGGER)
        if err is not None:
            raise err

    def _maintenance_loop(self) -> None:
        """Фоновый цикл обслуживания: шаг reap_interval_s, устойчив к ошибкам прохода."""
        interval = max(0.001, self._config.reap_interval_s)
        while not self._stop_event.wait(timeout=interval):
            try:
                self._maintenance_step()
            except Exception:
                _LOGGER.exception("resident pool maintenance step failed")

    def _maintenance_step(self) -> None:
        """Один проход обслуживания: мёртвые/карантинные, idle READY и RSS > max_rss_bytes."""
        idle_victims: list[_SlotEntry] = []
        rss_targets: list[tuple[str, ResidentProcessHandle, int]] = []
        with self._cv:
            if self._closed or self._stop_event.is_set():
                return
            before_count = len(self._slots)
            self._reap_quarantined_slots()
            self._remove_dead_ready_slots()
            now = time.monotonic()
            closed_any = len(self._slots) != before_count
            for entry in list(self._slots.values()):
                if not entry.dead and entry.state is SlotState.READY and entry.lease_id is None and (now - entry.last_used_mono) > self._config.idle_timeout_s:
                    _ = self._transition(entry, SlotEvent.Shutdown)
                    self._detach_for_teardown(entry)
                    idle_victims.append(entry)
                    closed_any = True
            if closed_any:
                self._cv.notify_all()
            if self._last_rss_check_mono is None or (now - self._last_rss_check_mono) >= self._config.rss_check_interval_s:
                for entry in self._slots.values():
                    if not entry.dead:
                        pgid = extract_handle_pgid(entry.handle)
                        if pgid > 0:
                            rss_targets.append((entry.slot_id, entry.handle, pgid))
                if rss_targets:
                    self._last_rss_check_mono = now

        if idle_victims:
            self._terminate_victims(idle_victims, self._config.cancel_grace_s, reason="idle")

        if not rss_targets:
            return

        over_limit: list[tuple[str, ResidentProcessHandle]] = []
        for slot_id, handle, pgid in rss_targets:
            if self._stop_event.is_set():
                return
            rss_bytes = get_pgid_rss_bytes(pgid)
            if rss_bytes is not None and rss_bytes > self._config.max_rss_bytes:
                over_limit.append((slot_id, handle))

        if not over_limit:
            return

        rss_victims: list[_SlotEntry] = []
        with self._cv:
            if self._closed or self._stop_event.is_set():
                return
            for slot_id, expected_handle in over_limit:
                entry = self._slots.get(slot_id)
                if entry is None or entry.dead or entry.handle is not expected_handle:
                    continue
                if entry.state is SlotState.READY and entry.lease_id is None:
                    _ = self._transition(entry, SlotEvent.Shutdown)
                    self._detach_for_teardown(entry)
                    rss_victims.append(entry)
                elif entry.lease_id is not None:
                    entry.rss_evict_pending = True
            if rss_victims:
                self._cv.notify_all()

        if rss_victims:
            self._terminate_victims(rss_victims, self._config.cancel_grace_s, reason="rss-exceeded")

    def _terminate_victims(self, entries: list[_SlotEntry], grace_s: float, reason: str = "evict") -> Exception | None:
        """Вывести слоты из _slots под _cv, завершить вне _cv и вернуть первую ошибку."""
        if not entries:
            return None
        with self._cv:
            changed = False
            for entry in entries:
                if self._slots.get(entry.slot_id) is entry:
                    entry.lease_id = None
                    _ = self._transition(entry, SlotEvent.Shutdown)
                    self._detach_for_teardown(entry)
                    changed = True
            if changed:
                self._cv.notify_all()

        try:
            first_error, failed_entries = terminate_entries(entries, self._terminate, grace_s, reason, _LOGGER)
            if failed_entries:
                self._record_failed_entries(failed_entries, reason)
            failed_ids = {id(e) for e in failed_entries}
            for entry in entries:
                if id(entry) not in failed_ids:
                    self._cleanup_zc_home(entry)
                    self._release_sizing_lease(entry)
            return first_error
        finally:
            with self._cv:
                for entry in entries:
                    self._closing_slot_ids.discard(entry.slot_id)
                self._cv.notify_all()

    def _record_failed_entries(self, failed_entries: list[_SlotEntry], reason: str) -> None:
        with self._cv:
            for entry in failed_entries:
                entry.lease_id = None
                entry.dead = True
                if not self._closed:
                    self._slots[entry.slot_id] = entry
                else:
                    _LOGGER.warning("orphan-risk %s slot %s pgid=%s remains after pool close", reason, entry.slot_id, extract_handle_pgid(entry.handle))
            if not self._closed:
                self._cv.notify_all()

    def _try_make_room(self, affinity_key: SlotAffinityKey, is_ephemeral: bool) -> bool:
        if self._config.max_total_slots is not None:
            return self._try_make_shared_room(affinity_key, is_ephemeral, self._config.max_total_slots)
        if is_ephemeral:
            eph_count = sum(1 for e in self._slots.values() if e.is_ephemeral)
            return eph_count < self._config.max_ephemeral_slots
        principal_limit = self._config.max_slots_per_principal or self._config.max_slots
        while True:
            hot_slots = [e for e in self._slots.values() if not e.is_ephemeral]
            principal_slots = [e for e in hot_slots if e.affinity_key.owner_hash == affinity_key.owner_hash]
            if is_stdio_pool_model_tier_protection_enabled():
                has_room, victim = plan_tier_eviction(
                    hot_slots, principal_slots, affinity_key.model,
                    (self._config.max_slots, principal_limit, self._config.high_tier_reserve_slots),
                )
                if has_room:
                    return True
            elif len(principal_slots) >= principal_limit:
                victim = self._least_recently_used_ready(principal_slots)
            elif len(hot_slots) < self._config.max_slots:
                return True
            else:
                victim = self._least_recently_used_ready(hot_slots)
            if victim is None:
                return False
            self._close_slot(victim, self._config.cancel_grace_s)

    def _try_make_shared_room(
        self, affinity_key: SlotAffinityKey, is_ephemeral: bool, total_cap: int,
    ) -> bool:
        """Keep every tracked process, including quarantined teardown, in one budget."""
        while True:
            eph_count = sum(e.is_ephemeral for e in self._slots.values())
            if is_ephemeral and eph_count >= self._config.max_ephemeral_slots:
                return False
            maximum = min(self._config.max_slots, max(0, total_cap - eph_count))
            if not is_ephemeral and maximum == 0:
                return False
            principal_limit = min(self._config.max_slots_per_principal or maximum, maximum)
            total_occupied = len(self._slots) + len(self._closing_slot_ids)
            hot_slots = [e for e in self._slots.values() if not e.is_ephemeral]
            principal_slots = [e for e in hot_slots if e.affinity_key.owner_hash == affinity_key.owner_hash]
            if is_ephemeral and total_occupied < total_cap:
                return True
            capacity = len(hot_slots) if is_ephemeral else maximum
            if is_stdio_pool_model_tier_protection_enabled():
                has_room, victim = plan_tier_eviction(
                    hot_slots, [] if is_ephemeral else principal_slots, affinity_key.model,
                    (capacity, capacity if is_ephemeral else principal_limit,
                     min(self._config.high_tier_reserve_slots, capacity)),
                )
                if has_room and total_occupied < total_cap:
                    return True
            elif not is_ephemeral and len(principal_slots) >= principal_limit:
                victim = self._least_recently_used_ready(principal_slots)
            elif not is_ephemeral and len(hot_slots) < maximum and total_occupied < total_cap:
                return True
            else:
                victim = self._least_recently_used_ready(hot_slots)
            if victim is None or victim.state is not SlotState.READY:
                return False
            self._close_slot(victim, self._config.cancel_grace_s)
            if any(e is victim for e in self._slots.values()):
                return False

    def idle_binding(self, affinity_key: SlotAffinityKey) -> SlotBinding | None:
        res: SlotBinding | None = None
        with self._cv:
            entry = self._find_reusable(affinity_key)
            if entry:
                if not entry.lease_id:
                    res = SlotBinding(entry.slot_id, entry.handle.generation)
        return res

    def _detach_for_teardown(self, entry: _SlotEntry) -> None:
        """Shared capacity stays reserved while termination runs outside the lock."""
        _ = self._slots.pop(entry.slot_id, None)
        if self._config.max_total_slots is not None:
            self._closing_slot_ids.add(entry.slot_id)

    def _detach_entry_locked(self, entry: _SlotEntry) -> None:
        entry.lease_id = "__closing__"
        self._transition(entry, SlotEvent.Shutdown)
        self._detach_for_teardown(entry)
        self._cv.notify_all()

    def close_if_idle(self, slot_id: str, generation: int) -> bool:
        target: _SlotEntry | None = None
        with self._cv:
            entry = self._slots.get(slot_id)
            if entry and not entry.dead and not entry.lease_id and entry.handle.generation == generation and (
                self._config.max_total_slots is None or entry.state is SlotState.READY
            ):
                self._detach_entry_locked(entry)
                target = entry
        if target:
            self._terminate_victims([target], self._config.cancel_grace_s, reason="idle-evict")
        return bool(target)

    def _find_reusable(self, affinity_key: SlotAffinityKey) -> _SlotEntry | None:
        for entry in self._slots.values():
            if not entry.is_ephemeral and not entry.dead and entry.affinity_key == affinity_key and entry.state is SlotState.READY and entry.handle.is_alive():
                return entry
        return None

    def _reap_quarantined_slots(self) -> None:
        for entry in list(self._slots.values()):
            if not entry.dead:
                continue
            pgid = getattr(entry.handle, "_pgid", getattr(entry.handle, "pid", 0))
            if not is_pgid_alive(pgid):
                if hasattr(entry.handle, "_pgid_dead"):
                    entry.handle._pgid_dead = True
                _ = self._slots.pop(entry.slot_id, None)
                self._cleanup_zc_home(entry)
                self._release_sizing_lease(entry)

    def _remove_dead_ready_slots(self) -> None:
        for entry in [e for e in self._slots.values() if not e.dead and e.state is SlotState.READY and not e.handle.is_alive()]:
            _ = self._transition(entry, SlotEvent.Eof)
            self._finish_teardown(entry, self._config.cancel_grace_s)

    @staticmethod
    def _least_recently_used_ready(entries: Iterable[_SlotEntry]) -> _SlotEntry | None:
        ready = [e for e in entries if not e.dead and e.state is SlotState.READY]
        return min(ready, key=lambda entry: entry.last_used_mono, default=None)

    @staticmethod
    def _reserve_sizing(decision: object) -> object:
        if getattr(decision, "mode", None) != "enforce":
            return None
        rss = getattr(getattr(decision, "applied", None), "slot_rss_bytes", 0)
        if isinstance(rss, bool) or not isinstance(rss, int) or rss <= 0:
            return None
        gen = getattr(decision, "generation", 0)
        lease = get_default_ledger().try_reserve(gen if isinstance(gen, int) and not isinstance(gen, bool) else 0, rss)
        if lease is None:
            raise RuntimeError("sizing_memory_admission: insufficient memory budget for slot")
        return lease

    @staticmethod
    def _release_sizing_lease(target: object) -> None:
        lease = getattr(target, "sizing_lease", target)
        if lease is not None and callable(rel := getattr(lease, "release", None)):
            rel()
        if hasattr(target, "sizing_lease"):
            setattr(target, "sizing_lease", None)

    @staticmethod
    def _is_sizing_compatible(entry: _SlotEntry, decision: object) -> bool:
        sized = _sizing_limits(decision)
        cur_enforce = bool(sized)
        was_enforce = entry.sizing_lease is not None or getattr(entry.handle, "sizing_mode", "off") == "enforce"
        if was_enforce != cur_enforce:
            return False
        if not cur_enforce:
            return True
        if entry.sizing_lease is None:
            return False
        applied = getattr(decision, "applied", None) if getattr(decision, "mode", None) == "enforce" else decision
        req_rss = getattr(applied, "slot_rss_bytes", 0)
        if isinstance(req_rss, int) and not isinstance(req_rss, bool) and req_rss > 0 and getattr(entry.sizing_lease, "slot_rss_bytes", 0) < req_rss:
            return False
        h = entry.handle
        if any(isinstance(req, int) and not isinstance(req, bool) and getattr(h, attr, 0) != req for attr, req in (("frame_max_bytes", sized.get("frame_max_bytes")), ("stdout_queue_max_bytes", sized.get("stdout_queue_bytes")))):
            return False
        stdin_req = sized.get("stdin_max_bytes")
        return not (isinstance(stdin_req, int) and not isinstance(stdin_req, bool) and getattr(h, "_stdin_max_bytes", 0) < stdin_req)

    def _spawn_and_lease(
        self, affinity_key: SlotAffinityKey, argv_builder: Callable[[], list[str]],
        cwd: str, env: Mapping[str, str] | None, is_ephemeral: bool = False,
        zc_home_root: str | None = None, *, sizing_decision: object = None,
    ) -> _SlotEntry:
        sizing_lease = self._reserve_sizing(sizing_decision)
        try:
            handle = ResidentProcessHandle.spawn(argv_builder(), cwd=cwd, env=env, sizing_decision=sizing_decision)
        except BaseException:
            self._release_sizing_lease(sizing_lease)
            raise
        if zc_home_root:
            slot_dir = Path(zc_home_root).parent
            if slot_dir.name == "home":
                slot_dir = slot_dir.parent
            if slot_dir.name.startswith("zc-") and slot_dir.name != "zc-slots":
                try:
                    pgid = getattr(handle, "_pgid", None) or getattr(handle, "pid", 0)
                    record_zc_slot_owner(slot_dir, hub_pid=os.getpid(), slot_pgid=pgid, base_root=slot_dir.parent)
                except (OSError, ValueError) as exc:
                    _LOGGER.warning("zero-canon slot owner metadata update failed: %s (%s)", slot_dir, exc)
        entry = _SlotEntry(
            slot_id=uuid.uuid4().hex, affinity_key=affinity_key, handle=handle, state=SlotState.SPAWNING,
            last_used_mono=time.monotonic(), is_ephemeral=is_ephemeral, zc_home_root=zc_home_root, sizing_lease=sizing_lease,
        )
        _ = self._transition(entry, SlotEvent.InitOk)
        self._slots[entry.slot_id] = entry
        if entry.handle.is_alive():
            _ = self._transition(entry, SlotEvent.HandshakeOk)
        else:
            _ = self._transition(entry, SlotEvent.HandshakeFailed)
            self._finish_teardown(entry, self._config.cancel_grace_s)
            raise StdioProcessTerminated("resident process terminated during handshake")
        self._lease(entry)
        return entry

    def _lease(self, entry: _SlotEntry) -> None:
        _ = self._transition(entry, SlotEvent.Lease)
        entry.lease_id = uuid.uuid4().hex
        entry.last_used_mono = time.monotonic()

    def _close_slot(self, entry: _SlotEntry, grace_s: float) -> None:
        _ = self._transition(entry, SlotEvent.Shutdown)
        self._finish_teardown(entry, grace_s)

    def _finish_teardown(self, entry: _SlotEntry, grace_s: float) -> None:
        with self._cv:
            self._detach_for_teardown(entry)
        entry.lease_id = None
        terminated = False
        try:
            self._terminate(entry, grace_s)
            terminated = True
        except StdioProcessTerminated:
            raise
        except Exception:
            _LOGGER.exception("failed to terminate slot %s", entry.slot_id)
        finally:
            with self._cv:
                if terminated and getattr(entry.handle, "_pgid_dead", True):
                    _ = self._slots.pop(entry.slot_id, None)
                    self._cleanup_zc_home(entry)
                    self._release_sizing_lease(entry)
                else:
                    entry.dead = True
                    if not self._closed:
                        self._slots[entry.slot_id] = entry
                self._closing_slot_ids.discard(entry.slot_id)
                self._cv.notify_all()

    def _cleanup_zc_home(self, entry: _SlotEntry) -> None:
        """Удаляет keyed ZC HOME завершённого слота (если им не владеет другой живой слот): 0 зомби-каталогов."""
        root = entry.zc_home_root
        if not root:
            return
        with self._cv:
            if any(o is not entry and o.zc_home_root == root for o in self._slots.values()):
                return
        self._remove_zc_home(root)

    @staticmethod
    def _remove_zc_home(root: str) -> None:
        try:
            cleanup_zc_slot_home(Path(root))
            home = Path(root).parent
            for parent in (home, home.parent):  # `<slot>/home` и `<slot>`: оба создаёт `allocate_zc_slot_home`
                is_slot_dir = parent.name.startswith("zc-") and parent.name != "zc-slots"
                if parent.name == "home" or is_slot_dir:
                    if is_slot_dir:
                        entries = [p.name for p in parent.iterdir()] if parent.is_dir() else []
                        if entries == [".owner.json"]:
                            owner_meta = parent / ".owner.json"
                            if not owner_meta.is_symlink():
                                owner_meta.unlink(missing_ok=True)
                    try:
                        os.rmdir(parent)
                    except FileNotFoundError:
                        continue
        except (OSError, ValueError):
            _LOGGER.warning("zero-canon slot home cleanup failed: %s", root)

    def discard_unbound_zc_home(self, root: str) -> None:
        """Чистит keyed ZC HOME, если ни один слот пула им не владеет (спавн не состоялся)."""
        with self._cv:
            if any(e.zc_home_root == root for e in self._slots.values()):
                return
        self._remove_zc_home(root)

    @staticmethod
    def _transition(entry: _SlotEntry, event: SlotEvent) -> list[SlotEffect]:
        next_state, effects = step_slot_fsm(entry.state, event)
        entry.state = next_state
        return effects
    @staticmethod
    def _terminate(entry: _SlotEntry, grace_s: float) -> None:
        close_slot_mcp_gateway(entry.handle)
        _ = entry.handle.terminate_gracefully(grace_s=max(0.0, grace_s))
