"""Форматирование статусов, снимков и безопасный запуск тикера для quarantine v2."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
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


def safe_peek(state_dir: Path, key: str) -> dict[str, Any] | None:
    try:
        _, rec = Ledger(state_dir).peek_record(key)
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
        locked_until = float(raw_lock) if isinstance(raw_lock, (int, float)) else None
        return probe_retry_after_seconds(cfg, locked_until, now)
    until = float(rec.get("quarantine_until") or 0.0)
    return math.ceil(max(0.0, until - now)) if decision.reason != "ALLOWED" else 0


def format_status(
    key: str, decision: Any, rec: dict[str, Any] | None, now: float,
    mode_or_cfg: str | QuarantineConfig,
) -> dict[str, Any]:
    """Статус пары; принимает legacy mode либо полный cfg для Retry-After floor."""
    r = rec or {}
    cfg = mode_or_cfg if isinstance(mode_or_cfg, QuarantineConfig) else QuarantineConfig(MODE=mode_or_cfg)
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
    """Подключить резолвер транспорта BACKENDS к v2-трекеру (no-op для v1)."""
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
    """Запустить фоновый тикер v2-трекера с остановкой на drain_started (no-op для v1)."""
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
