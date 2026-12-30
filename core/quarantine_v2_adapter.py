"""Потокобезопасный фасад quarantine-machine v2 к контракту ModelPenaltyTracker моста."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from core.quarantine_cache_sync import QuotaCache, canonical_transport, mirror_quarantine
from core.quarantine_machine import EngineContext, Event, Ledger, LedgerError, acquire_probe
from core.quarantine_machine import clear, decide, gc, load_static_layer, parse_pair_key
from core.quarantine_machine import record_event, tick
from core.quarantine_machine.config import VALID_MODES
from core.quarantine_machine.state_machine import heartbeat_probe_lease, release_probe_lease
from core.quarantine_outcome import QuarantineOutcome, TerminalOutcomeRegistry
from core.quarantine_v2_config import QuarantineV2Settings, classify_bridge_reason, is_v2_enabled
from core.quarantine_v2_format import format_status, invalid_key_status, safe_peek
from core.quarantine_v2_format import safe_tick_step, sanitize_transport, snapshot_payload
from core.sq_composition import get_runtime
from core.sq_types import Outcome, PairKey

__all__ = ("QuarantineV2Settings", "QuarantineV2Tracker", "classify_bridge_reason", "is_v2_enabled")

_LOGGER = logging.getLogger(__name__)


class QuarantineV2Tracker:
    """Потокобезопасный фасад quarantine-machine v2 с обратной совместимостью API моста."""
    def __init__(
        self,
        settings: QuarantineV2Settings,
        *,
        clock: Callable[[], float] | None = None,
        transport_resolver: Callable[[str], str | None] | None = None,
        quota_cache: QuotaCache | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._settings = settings
        self._clock = clock or time.time
        self._transport_resolver = transport_resolver
        self._quota_cache = quota_cache
        self._ctx = EngineContext(
            state_dir=settings.state_dir,
            hard_exclude_path=settings.hard_exclude_path,
            model_notes_path=settings.model_notes_path,
            cfg=settings.cfg,
        )
        self._ticker: threading.Thread | None = None
        self._registry = TerminalOutcomeRegistry()
        self._mode_overridden = False
        self.storage_path = settings.state_dir / "ledger-v2.json"
        self.max_start_fails: int = settings.cfg.STORM_N
        self.cooldown_seconds: float = float(settings.cfg.BACKOFF_BASE_SECONDS)
        safe_tick_step(lambda: Ledger(settings.state_dir).migrate_alias_records())

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> QuarantineV2Tracker:
        return cls(QuarantineV2Settings.from_env(environ))

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._ctx.cfg.MODE == "enforcing"

    @property
    def mode(self) -> str:
        with self._lock:
            return self._ctx.cfg.MODE
    def set_transport_resolver(self, resolver: Callable[[str], str | None] | None) -> None:
        with self._lock:
            self._transport_resolver = resolver
    def resolve_pair_key(self, model_id: str, transport: str | None = None) -> str:
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("model must not be empty")
        raw = model_id.strip()
        if raw.lower() == "_meta":
            raise ValueError("'_meta' is reserved for quarantine metadata")
        if "|" in raw:
            parse_pair_key(raw)
            raw, transport = raw.split("|", 1)
        resolved = transport
        if resolved is None and self._transport_resolver is not None:
            resolved = self._transport_resolver(raw)
        tr = canonical_transport(sanitize_transport(resolved, self._settings.default_transport))
        key = f"{raw}|{tr}"
        parse_pair_key(key)
        return key
    def set_mode(self, mode: str) -> str:
        if mode not in VALID_MODES:
            raise ValueError(f"mode must be one of {sorted(VALID_MODES)}")
        with self._lock:
            self._ctx = replace(self._ctx, cfg=replace(self._ctx.cfg, MODE=mode))
            self._mode_overridden = True
            return mode
    def _mode_meta(self) -> dict[str, Any]:
        """Источник режима; in-memory set_mode не персистентен (AD-007)."""
        src = "dynamic_config" if self._mode_overridden else self._settings.mode_source
        return {"mode_source": src, "mode_persisted": not self._mode_overridden}
    def _safe_key(self, model_id: str, transport: str | None) -> str | None:
        try:
            return self.resolve_pair_key(model_id, transport)
        except ValueError as exc:
            _LOGGER.warning("quarantine-v2 ignoring invalid model key %r: %s", model_id, exc)
            return None

    def set_enabled(self, enabled: bool) -> bool:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        self.set_mode("enforcing" if enabled else "shadow")
        return self.enabled
    def get_model_status(self, model_id: str, transport: str | None = None) -> dict[str, Any]:
        now = float(self._clock())
        with self._lock:
            ctx = self._ctx
            try:
                key = self.resolve_pair_key(model_id, transport)
            except ValueError as exc:
                return invalid_key_status(str(model_id), str(exc), ctx.cfg.MODE)
            decision = decide(ctx, key, now, journal=False)
            rec = safe_peek(ctx.state_dir, key, read_only=True)
            return {**format_status(key, decision, rec, now, ctx.cfg), **self._mode_meta()}
    def is_penalized(self, model_id: str, transport: str | None = None) -> tuple[bool, float]:
        st = self.get_model_status(model_id, transport)
        return bool(st["is_penalized"]), float(st["remaining_cooldown"])
    def try_acquire_probe(
        self, model_id: str, transport: str | None = None, request_id: str | None = None
    ) -> bool:
        """Запрашивает эксклюзивный probe-слот; request_id привязывает лизу к запросу (AD-003)."""
        now = float(self._clock())
        with self._lock:
            key = self._safe_key(model_id, transport)
            return key is not None and bool(acquire_probe(self._ctx, key, now, request_id).granted)
    def allow_probe_if_reserved(
        self, model_id: str, stat: Mapping[str, Any], transport: str | None = None,
        request_id: str | None = None,
    ) -> bool:
        """Пропускает ровно один probe-запрос, когда статус модели PROBE_RESERVED."""
        if stat.get("state") == "PROBE" and stat.get("reason") == "PROBE_RESERVED":
            return self.try_acquire_probe(model_id, transport, request_id)
        return False
    def heartbeat_probe(
        self, model_id: str, transport: str | None, request_id: str, idle_timeout_s: float | None = None
    ) -> bool:
        """Продлевает лизу пробы владельца в sliding-окне idle_timeout_s."""
        now = float(self._clock())
        with self._lock:
            key = self._safe_key(model_id, transport)
            return key is not None and heartbeat_probe_lease(self._ctx, key, request_id, now, idle_timeout_s)
    def release_probe(self, model_id: str, transport: str | None, request_id: str, reason: str) -> bool:
        """Немедленно снимает лизу владельца (client_gone/discard)."""
        now = float(self._clock())
        with self._lock:
            key = self._safe_key(model_id, transport)
            return key is not None and release_probe_lease(self._ctx, key, request_id, now, reason)
    def record_terminal_outcome(self, outcome: QuarantineOutcome) -> bool:
        """Ровно один терминальный исход на request_id; False — повтор, штраф не усиливается."""
        if not self._registry.record_once(outcome):
            return False
        kw = {"transport": outcome.transport, "request_id": outcome.request_id}
        if outcome.error_reason or not 200 <= outcome.status < 300:
            self.record_start_failure(
                outcome.model_id, outcome.error_reason, outcome.quota_reset_seconds, **kw
            )
        else:
            self.record_start_success(outcome.model_id, **kw)
        return True
    def _event_source_for_key(self, key: str, now: float) -> str:
        rec = safe_peek(self._ctx.state_dir, key)
        if rec is not None and rec.get("state") == "PROBE":
            locked = rec.get("probe_locked_until")
            if isinstance(locked, (int, float)) and now < float(locked):
                return "probe"
        return "traffic"
    def record_start_failure(
        self,
        model_id: str,
        error_reason: str = "",
        quota_reset_seconds: float | None = None,
        *,
        transport: str | None = None,
        request_id: str | None = None,
    ) -> tuple[bool, int, float]:
        now = float(self._clock())
        with self._lock:
            if (key := self._safe_key(model_id, transport)) is None:
                return False, 0, 0.0
            if (runtime := get_runtime()).is_enabled():
                runtime.record_outcome(pair := PairKey(*key.split("|", 1)), Outcome.FAIL_OTHER, now, quota_reset_seconds)
                rec_sq = runtime.owner.snapshot(pair)
                return (not runtime.decide_route(pair.model_id, pair.transport_id, now).allow,
                        rec_sq.consecutive_failures if rec_sq else 0, rec_sq.quarantine_until_s if rec_sq else 0.0)
            klass = classify_bridge_reason(error_reason)
            ev = Event(key, klass, source=self._event_source_for_key(key, now), quota_reset_seconds=quota_reset_seconds)
            rec = record_event(self._ctx, ev, now, request_id)
            decision = decide(self._ctx, key, now)
            rec_dict = dict(rec) if rec is not None else safe_peek(self._ctx.state_dir, key)
            mode, quota_cache, state_dir = self._ctx.cfg.MODE, self._quota_cache, self._ctx.state_dir
            st = format_status(key, decision, rec_dict, now, self._ctx.cfg.MODE)
        mirror_quarantine(key, rec_dict, now, mode, quota_cache, state_dir=state_dir)
        return bool(st["is_penalized"]), int(st["fails"]), float(st["penalized_until"])
    def record_start_success(
        self, model_id: str, transport: str | None = None, request_id: str | None = None
    ) -> None:
        now = float(self._clock())
        with self._lock:
            if (key := self._safe_key(model_id, transport)) is not None:
                if (runtime := get_runtime()).is_enabled():
                    return runtime.record_outcome(PairKey(*key.split("|", 1)), Outcome.SUCCESS, now)
                ev = Event(key, "OK_200", source=self._event_source_for_key(key, now))
                record_event(self._ctx, ev, now, request_id)
    def manually_penalize(
        self, model_id: str, duration_s: float = 300.0, transport: str | None = None
    ) -> dict[str, Any]:
        if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)):
            raise ValueError("duration_s must be non-negative finite")
        dur = float(duration_s)
        if not math.isfinite(dur) or dur < 0.0:
            raise ValueError("duration_s must be non-negative finite")
        now = float(self._clock())
        with self._lock:
            key = self.resolve_pair_key(model_id, transport)
            if dur == 0.0:
                clear(self._ctx, key, now, reset_escalation=False)
            else:
                record_event(self._ctx, Event(key, "QUOTA", quota_reset_seconds=dur), now)
            return self.get_model_status(model_id, transport)
    def unpenalize_model(self, model_id: str, transport: str | None = None) -> None:
        now = float(self._clock())
        with self._lock:
            if (runtime := get_runtime()).is_enabled():
                return runtime.unban(PairKey(*self.resolve_pair_key(model_id, transport).split("|", 1)), now)
            clear(self._ctx, self.resolve_pair_key(model_id, transport), now, reset_escalation=True)
    def reset_all(self) -> dict[str, list[str]]:
        now = float(self._clock())
        with self._lock:
            if (runtime := get_runtime()).is_enabled():
                pairs = [r.pair for r in runtime.owner.snapshots()]
                for pair in pairs:
                    runtime.unban(pair, now)
                return {"cleared": [f"{p.model_id}|{p.transport_id}" for p in pairs], "skipped_legacy": [], "skipped_hard_excluded": []}
            snap = Ledger(self._ctx.state_dir).read_snapshot()
            buckets: dict[str, list[str]] = {k: [] for k in ("CLEARED", "LEGACY_NOOP", "HARD_EXCLUDED", "NOT_FOUND")}
            errors: list[str] = []
            for key in sorted(snap["records"]):
                res = clear(self._ctx, key, now, reset_escalation=True)
                target = buckets.get(res.reason)
                if target is None:
                    errors.append(f"{key}:{res.reason}")
                else:
                    target.append(key)
            if errors:
                raise LedgerError(f"reset_all incomplete: {', '.join(errors)}")
            return {
                "cleared": buckets["CLEARED"],
                "skipped_legacy": buckets["LEGACY_NOOP"],
                "skipped_hard_excluded": buckets["HARD_EXCLUDED"],
            }
    def tick_now(self) -> bool:
        if (runtime := get_runtime()).is_enabled():
            return bool(runtime.tick(float(self._clock())))
        with self._lock:
            return tick(self._ctx, float(self._clock()))
    def gc_now(self) -> int:
        with self._lock:
            return gc(self._ctx, float(self._clock()))
    def get_quarantine_payload(self, all_catalog_models: list[str] | None = None) -> dict[str, Any]:
        now = float(self._clock())
        with self._lock:
            ctx = self._ctx
            layer = load_static_layer(ctx.hard_exclude_path, ctx.model_notes_path)
            penalized, records_view, last_tick, read_err = snapshot_payload(ctx, now)
            payload: dict[str, Any] = dict(
                engine="v2", mode=ctx.cfg.MODE, enabled=self.enabled, max_start_fails=self.max_start_fails,
                cooldown_seconds=self.cooldown_seconds, penalized_count=len(penalized), penalized_models=penalized,
                available_models=all_catalog_models or [], v2={
                    "state_dir": str(ctx.state_dir), "hard_exclude_verified": layer.verified, "hard_exclude_count": layer.count,
                    "hard_exclude_error": layer.error, "last_tick_at": last_tick, "read_error": read_err, "records_count": len(records_view),
                    "records": records_view, "config_sources": dict(self._settings.config_sources), **self._mode_meta()})
        if (runtime := get_runtime()).is_enabled():
            from core import quarantine_projection as projection
            records, max_pairs = runtime.owner.snapshot_records_readonly()
            sq_entries: list[dict[str, Any]] = []
            for record in records:
                key, until = f"{record.pair.model_id}|{record.pair.transport_id}", max(float(record.quarantine_until_s), float(record.quota_hold_until_s))
                if record.state.value != "LIVE" or until > now:
                    last_err = outcome.value if (outcome := record.last_outcome) is not None and outcome != type(outcome).SUCCESS else None
                    sq_entries.append(projection.project_sq_admin_entry(
                        dict(model=key, fails=record.consecutive_failures, is_penalized=True, penalized_until=until, remaining_cooldown=max(0.0, until - now), last_fail_at=0.0, last_error=last_err),
                        now_s=now, transport=record.pair.transport_id, key=key, state=record.state.value, last_detail=str(record.last_detail or "")))
            merged = projection.merge_v2_and_sq_entries(penalized, sq_entries)
            cap = projection.build_sq_capacity_summary(tracked_pairs=len(records), max_pairs=max_pairs, non_live_pairs=len(sq_entries))
            payload.update(penalized_count=len(merged), penalized_models=merged, sq_capacity=cap)
        return payload
    def start_ticker(self, stop_event: threading.Event | None = None) -> threading.Thread:
        """Запускает фоновый поток tick/gc v2; останавливается по stop_event."""
        with self._lock:
            if self._ticker is not None and self._ticker.is_alive():
                return self._ticker
            stopper = stop_event or threading.Event()
            tick_s, gc_s = self._settings.tick_interval_s, self._settings.gc_interval_s
            def _loop() -> None:
                last_gc = time.monotonic()
                safe_tick_step(self.tick_now)
                while not stopper.wait(tick_s):
                    safe_tick_step(self.tick_now)
                    if _should_run_gc(time.monotonic() - last_gc, gc_s):
                        safe_tick_step(self.gc_now)
                        last_gc = time.monotonic()

            thread = threading.Thread(target=_loop, daemon=True, name="quarantine-v2-ticker")
            thread.start()
            self._ticker = thread
            return thread


def _should_run_gc(elapsed_s: float, interval_s: float) -> bool:
    return elapsed_s >= interval_s


def create_penalty_tracker(v1_factory: Callable[[], Any]) -> Any:
    """Создать v2-трекер при включённом флаге BRIDGE_QUARANTINE_V2_ENABLED, иначе v1."""
    return QuarantineV2Tracker.from_env() if is_v2_enabled() else v1_factory()
