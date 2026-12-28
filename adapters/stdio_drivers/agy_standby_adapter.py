"""Адаптер тёплого пула (DemandStandbyPool) для agy-транспорта."""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from core.stdio_resident.demand_standby_pool import ClaimedSlot, DemandStandbyPool
from core.stdio_resident.process_reaper import get_pgid_rss_bytes
from core.stdio_resident.standby_pool_fsm import ProfileKey, WarmSlotHandle

AGY_DEMAND_STANDBY_ENV = "BRIDGE_AGY_DEMAND_STANDBY_ENABLED"
_HOME_PREFIX = "agy-standby-"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_BYTES_PER_MB = 1024.0 * 1024.0


def is_agy_demand_standby_enabled(env: Mapping[str, str] | None = None, dynamic: Mapping[str, object] | None = None) -> bool:
    """Проверяет kill-switch пула agy (по умолчанию выключен; env > dynamic)."""
    source = os.environ if env is None else env
    raw = source.get(AGY_DEMAND_STANDBY_ENV)
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in _TRUTHY
    if dynamic is not None and AGY_DEMAND_STANDBY_ENV in dynamic:
        val = dynamic[AGY_DEMAND_STANDBY_ENV]
        return val if isinstance(val, bool) else isinstance(val, str) and val.strip().lower() in _TRUTHY
    return False


@dataclass
class AgyWarmHandle:
    """Типизированный дескриптор тёплого agy-слота."""

    transport: object
    profile: ProfileKey
    home_dir: Path
    pgid: int
    rss_fn: Callable[[int], int | None] | None = None


def _terminate_transport(transport: object) -> None:
    for method_name in ("terminate_group", "terminate_gracefully"):
        fn = getattr(transport, method_name, None)
        if callable(fn):
            with suppress(Exception):
                fn()
            return


class AgyStandbyAdapter:
    """Реализация протокола StandbyAdapter для agy-процессов."""

    def __init__(
        self,
        *,
        spawn_fn: Callable[[ProfileKey, Path, float], object] | None = None,
        cleanup_home_fn: Callable[[Path], None] | None = None,
        rss_bytes_fn: Callable[[int], int | None] | None = None,
        base_temp_dir: Path | None = None,
    ) -> None:
        self._spawn_fn = spawn_fn
        self._cleanup_home_fn = cleanup_home_fn
        self._rss_bytes_fn = rss_bytes_fn
        self._base_temp_dir = base_temp_dir

    def _cleanup_home(self, home_dir: Path) -> None:
        if not home_dir.name.startswith(_HOME_PREFIX):
            return
        with suppress(Exception):
            expected_parent = (
                Path(self._base_temp_dir) if self._base_temp_dir is not None else Path(tempfile.gettempdir())
            )
            if home_dir.resolve().parent != expected_parent.resolve():
                return
            if self._cleanup_home_fn is not None:
                self._cleanup_home_fn(home_dir)
            else:
                shutil.rmtree(home_dir, ignore_errors=True)

    def spawn_warm(self, profile: ProfileKey, *, timeout_s: float = 30.0) -> AgyWarmHandle:
        dir_arg = str(self._base_temp_dir) if self._base_temp_dir is not None else None
        home = Path(tempfile.mkdtemp(prefix=_HOME_PREFIX, dir=dir_arg))
        os.chmod(home, 0o700)
        if self._spawn_fn is None:
            self._cleanup_home(home)
            raise RuntimeError("agy_standby_spawn_unconfigured")
        try:
            transport = self._spawn_fn(profile, home, timeout_s)
        except BaseException:
            self._cleanup_home(home)
            raise
        raw_pgid = getattr(transport, "pgid", 0)
        pgid = raw_pgid if isinstance(raw_pgid, int) and not isinstance(raw_pgid, bool) else 0
        handle = AgyWarmHandle(transport, profile, home, pgid, self._rss_bytes_fn)
        if not self.is_alive(handle):
            self.dispose(handle)
            raise RuntimeError("agy_standby_dead_on_spawn")
        return handle

    def is_alive(self, handle: WarmSlotHandle) -> bool:
        if not isinstance(handle, AgyWarmHandle):
            raise TypeError("agy_standby_foreign_handle")
        checker = getattr(handle.transport, "is_alive", None)
        if not callable(checker):
            return False
        try:
            return bool(checker())
        except Exception:
            return False

    def claim(self, handle: WarmSlotHandle) -> AgyWarmHandle:
        if not isinstance(handle, AgyWarmHandle):
            raise TypeError("agy_standby_foreign_handle")
        if not self.is_alive(handle):
            raise RuntimeError("agy_standby_dead")
        return handle

    def dispose(self, handle: WarmSlotHandle) -> None:
        if not isinstance(handle, AgyWarmHandle):
            raise TypeError("agy_standby_foreign_handle")
        _terminate_transport(handle.transport)
        self._cleanup_home(handle.home_dir)

    def rss_mb(self, handle: WarmSlotHandle) -> float:
        if not isinstance(handle, AgyWarmHandle):
            raise TypeError("agy_standby_foreign_handle")
        if handle.pgid <= 0:
            return 0.0
        rss_fn = handle.rss_fn or self._rss_bytes_fn or get_pgid_rss_bytes
        try:
            raw = rss_fn(handle.pgid)
        except Exception:
            return 0.0
        return float(raw) / _BYTES_PER_MB if raw is not None and raw > 0 else 0.0


def agy_standby_profile(*, model: str, effort: str, is_zero_canon: bool, env_digest: str, emulate_tools: bool) -> ProfileKey | None:
    """Формирует ProfileKey с изоляцией zero-canon; пропускает auxiliary 0-tool запросы."""
    if not emulate_tools:
        return None
    review_profile = "zero-canon" if is_zero_canon else "standard"
    cwd_class = "zc-static" if is_zero_canon else "std"
    return ProfileKey("agy", model, effort, review_profile, env_digest, cwd_class)


_pool_lock = threading.Lock()
_pool: DemandStandbyPool | None = None
_atexit_registered = False


def active_agy_standby_count() -> int:
    """Возвращает число слотов без создания singleton-пула."""
    with _pool_lock:
        if _pool is None:
            return 0
        return int(cast(int, _pool.snapshot().get("slots", 0)))


def get_agy_standby_pool() -> DemandStandbyPool:
    """Возвращает ленивый singleton пула тёплых agy-слотов."""
    global _pool, _atexit_registered
    with _pool_lock:
        if _pool is None:
            _pool = DemandStandbyPool({"agy": AgyStandbyAdapter()})
        if not _atexit_registered:
            atexit.register(shutdown_agy_standby_pool)
            _atexit_registered = True
        return _pool


def shutdown_agy_standby_pool(timeout_s: float | None = None) -> int:
    """Останавливает singleton-пул; no-op, если пул не создан."""
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is None:
        return 0
    return pool.drain_and_shutdown() if timeout_s is None else pool.drain_and_shutdown(timeout_s)


def set_agy_standby_pool(pool: DemandStandbyPool | None) -> DemandStandbyPool | None:
    """Подменяет singleton-пул и возвращает предыдущий экземпляр."""
    global _pool
    with _pool_lock:
        prev, _pool = _pool, pool
        return prev


def claim_agy_standby(profile: ProfileKey | None, *, env: Mapping[str, str] | None = None, dynamic: Mapping[str, object] | None = None) -> ClaimedSlot | None:
    """Забирает тёплый слот при активном kill-switch, иначе возвращает None."""
    if profile is None or not is_agy_demand_standby_enabled(env, dynamic):
        return None
    return get_agy_standby_pool().claim(profile)
