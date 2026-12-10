"""Клиент квоты Muse (`muse-cli.sh usage --json`): single-flight, TTL от `monotonic()`, SWR."""

from __future__ import annotations

import json
import math
import os
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

_DEFAULT_TTL_S, _DEFAULT_TIMEOUT_S, _DEFAULT_FALLBACK_WAIT_S = 30.0, 15.0, 0.25
_TTL_ENV, _TIMEOUT_ENV = "MUSE_USAGE_CACHE_TTL_S", "MUSE_USAGE_TIMEOUT_S"
_BG_REFRESH_ENV, _HOT_WAIT_ENV = "MUSE_USAGE_BG_REFRESH_ENABLED", "MUSE_USAGE_HOT_WAIT_TIMEOUT_S"
_WRAPPER_ENV, _WRAPPER_SUFFIX = "MUSE_CLI_WRAPPER", ".config/muse-launch/muse-cli.sh"
_FALSY = frozenset(("0", "false", "off", "no"))

Runner = Callable[[list[str]], tuple[int, str, str]]
Clock = Callable[[], float]


@dataclass(frozen=True, slots=True)
class MuseUsageSnapshot:
    """Неизменяемый снимок квоты Muse."""

    status: str
    tier: str | None = None
    window_used_percent: float | None = None
    weekly_used_percent: float | None = None
    reset_at: int | None = None
    as_of_ms: int | None = None
    source: str | None = None
    error_code: str | None = None


def _unknown(error_code: str) -> MuseUsageSnapshot:
    return MuseUsageSnapshot(status="unknown", error_code=error_code)


def _positive_seconds(raw: object, default: float, *, allow_zero: bool = False) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return default if not math.isfinite(value) or (value < 0 if allow_zero else value <= 0) else value


def bg_refresh_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Фоновый SWR для usage (дефолт True; kill-switch 0/false/off/no)."""
    return (os.environ if environ is None else environ).get(_BG_REFRESH_ENV, "").strip().lower() not in _FALSY


def hot_wait_timeout_s(environ: Mapping[str, str] | None = None) -> float:
    """Таймаут ожидания на hot-path: 0.0 при bg_refresh, 0.25 при kill-switch, либо env >= 0."""
    env = os.environ if environ is None else environ
    default = 0.0 if bg_refresh_enabled(env) else _DEFAULT_FALLBACK_WAIT_S
    raw = env.get(_HOT_WAIT_ENV, "").strip()
    return default if not raw else _positive_seconds(raw, default, allow_zero=True)


def usage_ttl_s(environ: Mapping[str, str] | None = None) -> float:
    """TTL кэша usage в секундах: env или дефолт 30 с (ASM-004)."""
    return _positive_seconds((os.environ if environ is None else environ).get(_TTL_ENV, ""), _DEFAULT_TTL_S)


def resolve_wrapper_path(environ: Mapping[str, str] | None = None) -> str:
    """Путь обёртки запуска Muse: env или `~/.config/muse-launch/muse-cli.sh`."""
    env = os.environ if environ is None else environ
    if override := env.get(_WRAPPER_ENV, "").strip():
        return override
    return os.path.join(home, _WRAPPER_SUFFIX) if (home := env.get("HOME", "").strip()) else os.path.expanduser(os.path.join("~", _WRAPPER_SUFFIX))


def _mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _number(mapping: Mapping[str, object], key: str) -> float:
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    if not math.isfinite(number := float(value)):
        raise ValueError(f"{key} must be finite")
    return number


def _text(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _window(allowance: Mapping[str, object], key: str) -> tuple[float, int]:
    window = _mapping(allowance.get(key), key)
    return _number(window, "usedPercent"), int(_number(window, "resetsAtMs"))


def parse_usage_json(text: str) -> MuseUsageSnapshot:
    """Парсит `muse usage --json` (`schemaVersion: 1`); иначе `ValueError`."""
    try:
        payload = _mapping(json.loads(text), "payload")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid usage JSON") from exc
    version = payload.get("schemaVersion")
    if isinstance(version, bool) or version != 1:
        raise ValueError("unsupported usage schemaVersion")
    allowance = _mapping(payload.get("allowance"), "allowance")
    win_used, win_reset = _window(allowance, "window")
    week_used, week_reset = _window(allowance, "weekly")
    resets = [r // 1000 for used, r in ((win_used, win_reset), (week_used, week_reset)) if used >= 100]
    exhausted = bool(resets)
    return MuseUsageSnapshot(
        status="exhausted" if exhausted else "ok", tier=_text(allowance, "tier"),
        window_used_percent=win_used, weekly_used_percent=week_used,
        reset_at=max(resets) if exhausted else None, as_of_ms=int(_number(allowance, "asOfMs")), source=_text(allowance, "source"),
    )


def _default_runner(argv: list[str]) -> tuple[int, str, str]:
    timeout_s = _positive_seconds(os.environ.get(_TIMEOUT_ENV, ""), _DEFAULT_TIMEOUT_S)
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("muse usage timed out") from exc
    return done.returncode, done.stdout, done.stderr


class MuseUsageClient:
    """Единственный владелец состояния usage: кэш, inflight и замок."""

    def __init__(self, runner: Runner | None = None, *, ttl_s: float | None = None, wrapper_path: str | None = None, clock: Clock | None = None) -> None:
        self._runner: Runner = _default_runner if runner is None else runner
        self._ttl_s = usage_ttl_s() if ttl_s is None else _positive_seconds(ttl_s, _DEFAULT_TTL_S)
        self._wrapper_path = wrapper_path if wrapper_path else resolve_wrapper_path()
        self._clock: Clock = time.monotonic if clock is None else clock
        self._cache: tuple[MuseUsageSnapshot, float] | None = None
        self._inflight: threading.Event | None = None
        self._lock = threading.Lock()

    def _effective_ttl(self) -> float:
        from core.muse_budget_breaker import load_muse_budget_config
        cfg = load_muse_budget_config()
        return min(self._ttl_s, cfg.max_stale_age_s) if cfg.router_enabled and cfg.max_stale_age_s is not None else self._ttl_s

    def _fresh_entry(self) -> tuple[MuseUsageSnapshot, float] | None:
        if self._cache is None:
            return None
        snapshot, fetched_at = self._cache
        return (snapshot, fetched_at) if self._clock() - fetched_at < self._effective_ttl() else None

    def _release_inflight(self, event: threading.Event) -> None:
        with self._lock:
            if self._inflight is event:
                self._inflight = None
        event.set()

    def _run_refresh(self, event: threading.Event) -> MuseUsageSnapshot:
        try:
            snapshot = self._fetch()
            with self._lock:
                self._cache = (snapshot, self._clock())
            return snapshot
        finally:
            self._release_inflight(event)

    def _start_bg(self, event: threading.Event) -> None:
        try:
            threading.Thread(target=self._run_refresh, args=(event,), daemon=True).start()
        except RuntimeError:
            self._release_inflight(event)

    def _acquire_slot(self, force_refresh: bool) -> tuple[Any, Any, threading.Event | None, bool]:
        with self._lock:
            if not force_refresh and (fresh := self._fresh_entry()) is not None:
                return fresh, None, None, False
            stale = self._cache
            if self._inflight is not None:
                return None, stale, self._inflight, False
            self._inflight = threading.Event()
            return None, stale, self._inflight, True

    def _latest_entry(self) -> tuple[MuseUsageSnapshot, float] | None:
        with self._lock:
            return self._cache

    def _apply_policy(self, snapshot: MuseUsageSnapshot, *, stale_at: float | None = None) -> MuseUsageSnapshot:
        from core.muse_budget_breaker import apply_budget_policy
        return apply_budget_policy(snapshot, fetched_mono=stale_at, now_mono=self._clock())

    def _fallback_snapshot(self, entry: tuple[MuseUsageSnapshot, float] | None) -> MuseUsageSnapshot:
        return self._apply_policy(entry[0], stale_at=entry[1]) if entry is not None else self._apply_policy(_unknown("refresh_pending"))

    def warm_up(self) -> None:
        """Неблокирующе запускает фоновое обновление, если кэш ещё не прогрет."""
        if self._latest_entry() is None:
            _ = self.get_snapshot(wait_timeout_s=0.0)

    def get_snapshot(self, *, force_refresh: bool = False, wait_timeout_s: float | None = None) -> MuseUsageSnapshot:
        """Снимок квоты: TTL-кэш + single-flight; ``wait_timeout_s`` ограничивает блок на hot-path."""
        fresh, stale, event, leader = self._acquire_slot(force_refresh)
        if fresh is not None:
            return self._apply_policy(fresh[0], stale_at=fresh[1])
        assert event is not None
        if leader and wait_timeout_s is None:
            snap = self._run_refresh(event)
            latest = self._latest_entry()
            return self._apply_policy(snap, stale_at=latest[1] if latest is not None else self._clock())
        if leader:
            self._start_bg(event)
        if (wait_timeout_s is not None and wait_timeout_s <= 0) or not event.wait(timeout=wait_timeout_s):
            return self._fallback_snapshot(stale)
        return self._fallback_snapshot(self._latest_entry())

    def _fetch(self) -> MuseUsageSnapshot:
        try:
            rc, stdout, _stderr = self._runner([self._wrapper_path, "usage", "--json"])
        except TimeoutError:
            return _unknown("timeout")
        except FileNotFoundError:
            return _unknown("wrapper_not_found")
        except OSError:
            return _unknown("runner_os_error")
        except Exception:
            return _unknown("runner_error")
        if rc != 0:
            return _unknown(f"exit_{rc}")
        try:
            return parse_usage_json(stdout)
        except ValueError:
            return _unknown("invalid_usage_json")
