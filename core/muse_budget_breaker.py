"""Muse quota budget-breaker: configurable thresholds, asOfMs staleness, inflight cap & unknown policy."""

from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Protocol

from core.zc_static_cwd_and_source import load_dynamic_config_dict

ENV_ROUTER_ENABLED = "MUSE_USAGE_ROUTER_ENABLED"
ENV_WINDOW_PCT = "MUSE_USAGE_WINDOW_PCT"
ENV_WEEKLY_PCT = "MUSE_USAGE_WEEKLY_PCT"
ENV_MAX_STALE_AGE_S = "MUSE_USAGE_MAX_STALE_AGE_S"
ENV_INFLIGHT_MAX = "MUSE_USAGE_INFLIGHT_MAX"
ENV_UNKNOWN_POLICY = "MUSE_USAGE_UNKNOWN_POLICY"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_POLICIES = frozenset({"fail-open", "fail-closed"})


class SnapshotLike(Protocol):
    """Minimal snapshot protocol matching `MuseUsageSnapshot` without import cycles."""

    status: str
    window_used_percent: float | None
    weekly_used_percent: float | None
    reset_at: int | None
    as_of_ms: int | None
    error_code: str | None


@dataclass(frozen=True, slots=True)
class MuseBudgetConfig:
    """Runtime-configurable Muse quota thresholds and guard policies (SSOT: dynamic_config > env)."""

    router_enabled: bool = False
    window_pct: float | None = None
    weekly_pct: float | None = None
    max_stale_age_s: float | None = None
    inflight_max: int | None = None
    unknown_policy: str = "fail-open"


def _parse_float(raw: object, *, lo: float = 0.0, hi: float | None = None) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < lo or (hi is not None and val > hi):
        return None
    return val


def _parse_int(raw: object, *, lo: int = 1) -> int | None:
    if isinstance(raw, bool) or raw is None or raw == "":
        return None
    try:
        val = int(str(raw).strip())
    except ValueError:
        return None
    return val if val >= lo else None


def _parse_bool(raw: object) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return bool(raw) if raw in (0, 1) else None
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in _TRUTHY:
            return True
        if norm in _FALSY:
            return False
    return None


def _pick_setting(
    section: Mapping[str, object], key: str, env: Mapping[str, str], env_key: str, default: object = None,
) -> object:
    if key in section:
        val = section.get(key)
        if val is not None and not (isinstance(val, str) and not val.strip()):
            return val
    env_val = env.get(env_key)
    if env_val is not None and env_val.strip():
        return env_val.strip()
    return default


def load_muse_budget_config(environ: Mapping[str, str] | None = None) -> MuseBudgetConfig:
    """Load config with SSOT precedence: dynamic_config['muse_usage'] > env > safe defaults."""
    env = os.environ if environ is None else environ
    root_cfg = load_dynamic_config_dict(env)
    sec = root_cfg.get("muse_usage")
    section: Mapping[str, object] = sec if isinstance(sec, Mapping) else {}

    router_val: bool | None = None
    for candidate in (section.get("router_enabled"), root_cfg.get(ENV_ROUTER_ENABLED), env.get(ENV_ROUTER_ENABLED)):
        parsed = _parse_bool(candidate)
        if parsed is not None:
            router_val = parsed
            break
    router_enabled = bool(router_val) if router_val is not None else False

    win_pct = _parse_float(_pick_setting(section, "window_pct", env, ENV_WINDOW_PCT), lo=0.0, hi=100.0)
    week_pct = _parse_float(_pick_setting(section, "weekly_pct", env, ENV_WEEKLY_PCT), lo=0.0, hi=100.0)
    stale_s = _parse_float(_pick_setting(section, "max_stale_age_s", env, ENV_MAX_STALE_AGE_S), lo=0.1)
    inflight_max = _parse_int(_pick_setting(section, "inflight_max", env, ENV_INFLIGHT_MAX), lo=1)
    pol_raw = str(_pick_setting(section, "unknown_policy", env, ENV_UNKNOWN_POLICY, "fail-open") or "fail-open").strip().lower()
    policy = pol_raw if pol_raw in _POLICIES else "fail-open"
    return MuseBudgetConfig(
        router_enabled=router_enabled,
        window_pct=win_pct,
        weekly_pct=week_pct,
        max_stale_age_s=stale_s,
        inflight_max=inflight_max,
        unknown_policy=policy,
    )


def is_snapshot_fresh(
    snapshot: SnapshotLike,
    *,
    fetched_mono: float,
    now_mono: float,
    now_epoch_ms: float,
    max_stale_age_s: float | None,
) -> bool:
    """Check both monotonic age and upstream `asOfMs` freshness against `max_stale_age_s`."""
    if max_stale_age_s is None:
        return True
    mono_age = max(0.0, now_mono - fetched_mono)
    if mono_age > max_stale_age_s:
        return False
    if snapshot.as_of_ms is None:
        return False
    epoch_age_s = max(0.0, (now_epoch_ms - float(snapshot.as_of_ms)) / 1000.0)
    return epoch_age_s <= max_stale_age_s


class InflightQuotaGuard:
    """Bounded thread-safe in-flight slot reservation counter for concurrent Muse turns."""

    _lock: threading.Lock
    _active: int
    _local: threading.local

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._local = threading.local()

    def active_count(self) -> int:
        with self._lock:
            return self._active

    def active_other_count(self) -> int:
        held = int(getattr(self._local, "depth", 0))
        with self._lock:
            return max(0, self._active - held)

    def try_acquire(self, max_inflight: int | None) -> bool:
        with self._lock:
            if max_inflight is not None and self._active >= max_inflight:
                return False
            self._active += 1
        self._local.depth = int(getattr(self._local, "depth", 0)) + 1
        return True

    def release(self) -> None:
        held = int(getattr(self._local, "depth", 0))
        if held > 0:
            self._local.depth = held - 1
        with self._lock:
            if self._active > 0:
                self._active -= 1

    @contextmanager
    def reserve(self, max_inflight: int | None) -> Generator[bool]:
        acquired = self.try_acquire(max_inflight)
        try:
            yield acquired
        finally:
            if acquired:
                self.release()


_SHARED_INFLIGHT_GUARD = InflightQuotaGuard()


def shared_inflight_guard() -> InflightQuotaGuard:
    return _SHARED_INFLIGHT_GUARD


def _tripped_snapshot(base: Any, *, error_code: str) -> Any:
    return replace(base, status="exhausted", error_code=error_code)


def evaluate_snapshot(
    snapshot: Any,
    cfg: MuseBudgetConfig,
    *,
    active_inflight: int = 0,
) -> Any:
    """Apply inflight cap, soft thresholds, and unknown policy to a snapshot."""
    if cfg.inflight_max is not None and active_inflight >= cfg.inflight_max:
        return _tripped_snapshot(snapshot, error_code="inflight_cap_reached")
    if snapshot.status == "exhausted":
        return snapshot
    if snapshot.status == "unknown":
        if cfg.unknown_policy == "fail-closed":
            return _tripped_snapshot(snapshot, error_code=snapshot.error_code or "unknown_fail_closed")
        return snapshot
    win = snapshot.window_used_percent
    week = snapshot.weekly_used_percent
    win_hit = cfg.window_pct is not None and win is not None and win >= cfg.window_pct
    week_hit = cfg.weekly_pct is not None and week is not None and week >= cfg.weekly_pct
    if win_hit or week_hit:
        return _tripped_snapshot(snapshot, error_code="soft_threshold_exceeded")
    return snapshot


@contextmanager
def muse_inflight_scope(
    route: Any,
    *,
    environ: Mapping[str, str] | None = None,
    skip: bool = False,
) -> Generator[bool]:
    """Reserve an in-flight quota slot around a Muse turn when `inflight_max` is configured."""
    if skip:
        yield True
        return
    model = getattr(route, "model", None)
    backend = str(model.get("backend") or "").strip().lower() if isinstance(model, Mapping) else ""
    if not (backend == "muse" or backend.startswith("muse")):
        yield True
        return
    cfg = load_muse_budget_config(environ)
    if not cfg.router_enabled or cfg.inflight_max is None:
        yield True
        return
    with _SHARED_INFLIGHT_GUARD.reserve(cfg.inflight_max) as acquired:
        yield acquired


def reject_muse_inflight(route_or_handler: Any) -> None:
    """Emit 503 Muse exhaustion via `route.reject` when available, else `handler._send`."""
    reject_fn = getattr(route_or_handler, "reject", None)
    if callable(reject_fn):
        reject_fn(503, "muse_usage_exhausted", "Muse in-flight concurrency limit reached")
        return
    handler = getattr(route_or_handler, "handler", route_or_handler)
    handler._send(
        503,
        {
            "error": {
                "message": "Muse in-flight concurrency limit reached",
                "type": "muse_usage_exhausted",
                "code": 503,
                "error_code": "inflight_cap_reached",
            }
        },
    )


def apply_budget_policy(
    snapshot: Any,
    *,
    fetched_mono: float | None = None,
    now_mono: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> Any:
    """Thin facade for MuseUsageClient: enforce staleness, inflight cap & soft thresholds when router enabled."""
    cfg = load_muse_budget_config(environ)
    if not cfg.router_enabled:
        return snapshot
    candidate: Any = snapshot
    if snapshot.status not in {"unknown", "exhausted"} and fetched_mono is not None and now_mono is not None:
        if not is_snapshot_fresh(
            snapshot,
            fetched_mono=fetched_mono,
            now_mono=now_mono,
            now_epoch_ms=time.time() * 1000.0,
            max_stale_age_s=cfg.max_stale_age_s,
        ):
            candidate = replace(snapshot, status="unknown", reset_at=None, error_code="stale_expired")
    return evaluate_snapshot(candidate, cfg, active_inflight=_SHARED_INFLIGHT_GUARD.active_other_count())
