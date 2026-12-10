"""Форматирование статусов, снимков и безопасный запуск тикера для quarantine v2."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from functools import lru_cache
from inspect import signature
from pathlib import Path
from typing import Any

from core.quarantine_machine import EngineContext, Ledger, LedgerError, QuarantineConfig, decide
from core.quarantine_machine.probe import probe_retry_after_seconds

_LOGGER = logging.getLogger(__name__)


def sanitize_transport(raw: str | None, fallback: str) -> str:
    if isinstance(raw, str):
        clean = raw.strip()
        if clean and "|" not in clean and "*" not in clean:
            return clean
    return fallback


def safe_tick_step(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - фоновый тикер не должен ронять мост
        _LOGGER.warning("quarantine-v2 ticker step failed: %s", exc)


def safe_peek(state_dir: Path, key: str, *, read_only: bool = False) -> dict[str, Any] | None:
    try:
        _, rec = Ledger(state_dir).peek_record(key, read_only=read_only)
        return dict(rec) if rec is not None else None
    except LedgerError:
        return None


def invalid_key_status(model: str, err: str, mode: str) -> dict[str, Any]:
    return {
        "model": model, "key": model, "fails": 0, "is_penalized": True,
        "remaining_cooldown": 0.0, "penalized_until": 0.0, "last_fail_at": 0.0,
        "last_error": err, "state": "INVALID", "reason": "INVALID_KEY",
        "would_deny": True, "escalation_level": 0, "mode": mode,
    }


def _status_retry_after(
    decision: Any, rec: Mapping[str, Any], now: float, cfg: QuarantineConfig
) -> int:
    """Целый Retry-After: cooldown для карантина и остаток probe-лизы с configured floor."""
    raw_lock = rec.get("probe_locked_until")
    if str(rec.get("state", "LIVE")) == "PROBE" and decision.reason != "ALLOWED":
        locked_until = float(raw_lock) if isinstance(raw_lock, (int, float)) and not isinstance(raw_lock, bool) else None
        return probe_retry_after_seconds(cfg, locked_until, now)
    until = float(rec.get("quarantine_until") or 0.0)
    return math.ceil(max(0.0, until - now)) if decision.reason != "ALLOWED" else 0


def format_status(
    key: str, decision: Any, rec: dict[str, Any] | None, now: float,
    mode: str | QuarantineConfig,
) -> dict[str, Any]:
    """Статус пары; принимает legacy mode либо полный cfg для Retry-After floor."""
    r = rec or {}
    cfg = mode if isinstance(mode, QuarantineConfig) else QuarantineConfig(MODE=mode)
    until = float(r.get("quarantine_until") or 0.0)
    is_pen = not decision.allowed
    remaining = max(0.0, until - now) if (is_pen and until > now) else 0.0
    status = {
        "model": key.split("|", 1)[0],
        "key": key,
        "fails": len(r.get("fail_timestamps", [])),
        "is_penalized": is_pen,
        "remaining_cooldown": remaining,
        "penalized_until": until if is_pen else 0.0,
        "last_fail_at": float(r.get("last_event_at") or 0.0),
        "last_error": None if decision.allowed else decision.reason,
        "state": str(r.get("state", "LIVE")),
        "reason": decision.reason,
        "would_deny": bool(decision.would_deny),
        "escalation_level": int(r.get("escalation_level", 0)),
        "mode": cfg.MODE,
        "retry_after_s": _status_retry_after(decision, r, now, cfg),
    }
    return status


def retry_after_header_seconds(stat: Mapping[str, Any]) -> int:
    """Целый Retry-After >= 1: ceil(retry_after_s) для конечного положительного числа, иначе cooldown."""
    raw = stat.get("retry_after_s")
    if not isinstance(raw, bool) and isinstance(raw, (int, float)) and math.isfinite(raw) and raw > 0:
        return max(1, math.ceil(raw))
    return max(1, math.ceil(float(stat["remaining_cooldown"])))


@lru_cache(maxsize=64)
def _accepts_request_id(probe: Any) -> bool:
    try:
        params = signature(probe).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "request_id" or p.kind is p.VAR_KEYWORD for p in params)


def allow_probe_for_request(tracker: Any, model_key: str, stat: Mapping[str, Any], request_id: str | None) -> bool:
    """Пропускает probe-запрос; request_id передаётся, только если сигнатура probe его принимает (кэш)."""
    probe: Any = getattr(tracker, "allow_probe_if_reserved", lambda _k, _s, **_kw: False)
    func = getattr(probe, "__func__", probe)
    try:
        accepts = _accepts_request_id(func)
    except TypeError:  # нехешируемый callable
        accepts = _accepts_request_id.__wrapped__(func)
    return bool(probe(model_key, stat, request_id=request_id) if accepts else probe(model_key, stat))


def snapshot_payload(
    ctx: EngineContext, now: float
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], float | None, str | None]:
    try:
        snap = Ledger(ctx.state_dir).read_snapshot()
    except LedgerError as exc:
        return [], {}, None, str(exc)
    penalized: list[dict[str, Any]] = []
    records_view: dict[str, dict[str, Any]] = {}
    for key, rec in sorted(snap["records"].items()):
        dec = decide(ctx, key, now)
        st = format_status(key, dec, dict(rec), now, ctx.cfg)
        records_view[key] = st
        if not dec.allowed:
            penalized.append(st)
    return penalized, records_view, snap["meta"]["last_tick_at"], None


def wire_bridge_tracker(tracker: Any, backends_getter: Any) -> Any:
    """Install lazy SQ registry discovery for both tracker generations."""
    from core.sq_composition import get_runtime
    from core.sq_probe_wiring import ProbeRegistryWiring

    def _probe_registry() -> Any:
        registry = backends_getter()
        return registry if callable(getattr(registry, "adapters", None)) else None

    runtime = get_runtime()
    if runtime.wiring is None:
        runtime.wiring = ProbeRegistryWiring(
            _probe_registry, runtime.dispatcher, runtime.invalidate_transport,
            register_transport=runtime.register_transport,
            cache_path=runtime._explicit_cache_path,
        )
    if hasattr(tracker, "set_transport_resolver"):
        def _resolve(model_id: str) -> str | None:
            try:
                backends = backends_getter()
                adapter = backends.adapter_for_model(model_id) if backends is not None else None
                return getattr(adapter, "id", None) if adapter is not None else None
            except Exception:  # noqa: BLE001 - сбой резолвера не должен ронять горячий путь
                return None

        tracker.set_transport_resolver(_resolve)
    return tracker


def start_bridge_tracker(tracker: Any, lifecycle: Any) -> None:
    """Start SQ independently of optional v2 ticking, sharing facade drain."""
    from core.sq_composition import get_runtime

    # Resolve LazyBridgeTracker first, so its registry binding is installed.
    if isinstance(tracker, LazyBridgeTracker):
        tracker = tracker._target()
    get_runtime().lifecycle.start(drain_event=getattr(lifecycle, "drain_started", None))
    if hasattr(tracker, "start_ticker"):
        tracker.start_ticker(getattr(lifecycle, "drain_started", None))


class LazyBridgeTracker:
    """Откладывает создание синглтона трекера до первого обращения, чтобы поздний env работал."""

    def __init__(self, factory: Callable[[], Any], backends_getter: Callable[[], Any]) -> None:
        object.__setattr__(self, "_factory", factory)
        object.__setattr__(self, "_backends_getter", backends_getter)
        object.__setattr__(self, "_wired", None)

    def _target(self) -> Any:
        target = object.__getattribute__(self, "_factory")()
        if object.__getattribute__(self, "_wired") is not target:
            wire_bridge_tracker(target, object.__getattribute__(self, "_backends_getter"))
            object.__setattr__(self, "_wired", target)
        return target

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._target(), name, value)
