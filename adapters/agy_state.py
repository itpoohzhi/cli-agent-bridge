"""Instance-owned состояние адаптера `agy` (W06, M-MOD-I4).

Модуль не импортирует ``bridges.*`` ни ``agy_runtime.*``: 14 legacy stateful-модулей
``agy_runtime/*`` здесь только ПЕРЕЧИСЛЕНЫ как контракт учёта покрытия, без импорта.
Нет module-level изменяемых коллекций: всё состояние — на экземпляре `AgyAdapterState`.
"""

from __future__ import annotations

import errno
import fcntl
import io
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

__all__ = [
    "FORBIDDEN_LEGACY_AGY_MODULES",
    "STATE_OWNER_POSITIONS",
    "NamespaceLockError",
    "NamespaceLock",
    "AdmissionState",
    "SessionsState",
    "ProbesCacheState",
    "HygieneImagesState",
    "SupervisorLosslessState",
    "AgyAdapterState",
]

# 14 legacy stateful-модулей agy_runtime/* — только имена, без импорта.
FORBIDDEN_LEGACY_AGY_MODULES: Final[tuple[str, ...]] = (
    "auth_generation", "capability_guard", "deadline_ingress", "effort_reject_fallback",
    "long_session_config", "lossless_delivery_sync", "lossless_failure_bridge",
    "lossless_prompt_facade", "lossless_streaming_delivery", "process_supervisor",
    "session_resume_adapter", "slot_and_session", "sse_body_runner", "zero_canon_profile",
)

# 33 legacy server-позиции [E-11] -> субконтейнер.
_SERVER_POSITIONS: Final[tuple[tuple[str, str], ...]] = (
    ("_ANTHROPIC_PROBE", "probes_cache"), ("_LIVE_CATALOG_PROBE", "probes_cache"),
    ("_HYGIENE_LOCK", "hygiene_images"), ("_HYGIENE_RT", "hygiene_images"),
    ("_PERSISTENT_POOL", "supervisor_lossless"), ("_config_lock", "probes_cache"),
    ("_AGY_HOME_LOCK", "hygiene_images"), ("_AGY_AUTH_SIGNATURES", "probes_cache"),
    ("_active", "admission"), ("_active_lock", "admission"),
    ("_slots", "admission"), ("_last_ok", "admission"),
    ("_session_store_lock", "sessions"), ("_session_store", "sessions"),
    ("_in_flight_cids", "sessions"), ("_sessions_file_lock", "sessions"),
    ("_active_cid_owners", "sessions"), ("_sqlite_guard_lock", "sessions"),
    ("_sha_cache_lock", "probes_cache"), ("_sha_compute_lock", "probes_cache"),
    ("_sha_cache", "probes_cache"), ("_image_flag_lock", "hygiene_images"),
    ("_image_fallback_flag_lock", "hygiene_images"), ("_active_img_dirs", "hygiene_images"),
    ("_retained_img_dirs", "hygiene_images"), ("_COLD_FLAGS", "probes_cache"),
    ("_cfg_lock", "probes_cache"), ("_WAL_CHECKPOINT_LOCK", "sessions"),
    ("_JOB_REGISTRY", "supervisor_lossless"), ("_supervisor", "supervisor_lossless"),
    ("_LIFECYCLE", "supervisor_lossless"), ("_CONTINUITY", "sessions"),
    ("_NOTICE_POLICY", "hygiene_images"),
)

_RUNTIME_GROUPS: Final[dict[str, str]] = {
    "process_supervisor": "supervisor_lossless", "lossless_delivery_sync": "supervisor_lossless",
    "lossless_failure_bridge": "supervisor_lossless", "lossless_prompt_facade": "supervisor_lossless",
    "lossless_streaming_delivery": "supervisor_lossless", "sse_body_runner": "supervisor_lossless",
    "slot_and_session": "sessions", "session_resume_adapter": "sessions", "long_session_config": "sessions",
    "deadline_ingress": "admission", "effort_reject_fallback": "admission",
}
# 14 областей agy_runtime/* -> субконтейнер (остальные 3 модуля — probes_cache по умолчанию).
_RUNTIME_POSITIONS: Final[tuple[tuple[str, str], ...]] = tuple(
    (f"agy_runtime.{name}", _RUNTIME_GROUPS.get(name, "probes_cache"))
    for name in FORBIDDEN_LEGACY_AGY_MODULES
)

# Ровно 47 пар (33 server-позиции + 14 agy_runtime/* областей), 5 субконтейнеров.
STATE_OWNER_POSITIONS: Final[tuple[tuple[str, str], ...]] = _SERVER_POSITIONS + _RUNTIME_POSITIONS
_SUBCONTAINERS: Final[frozenset[str]] = frozenset(
    {"admission", "sessions", "probes_cache", "hygiene_images", "supervisor_lossless"}
)


class NamespaceLockError(RuntimeError):
    """Другой экземпляр уже держит эксклюзивный lock на этом namespace."""


class NamespaceLock:
    """Эксклюзивный `fcntl.flock` на `<namespace_dir>/.agy-instance.lock`."""

    def __init__(self, namespace_dir: Path) -> None:
        self._path: Path = namespace_dir / ".agy-instance.lock"
        self._fh: io.TextIOWrapper | None = None

    def acquire(self) -> None:
        """Поднимает lock-файл и берёт эксклюзивный неблокирующий flock."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self._path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise NamespaceLockError(f"namespace уже занят: {self._path}") from exc
            raise
        self._fh = fh

    def release(self) -> None:
        """Идемпотентно освобождает lock и закрывает дескриптор."""
        if self._fh is None:
            return
        fh, self._fh = self._fh, None
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


@dataclass(slots=True)
class AdmissionState:
    """Приём и drain-линеаризация активных ходов (position group `admission`)."""

    active_count: int = 0
    draining: bool = False
    drain_generation: int = 0
    replenishment_blocked: bool = False
    last_ok_mono: float = 0.0
    active_turn_ids: set[str] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def try_admit(self, turn_id: str, max_concurrent: int) -> bool:
        """Атомарно допускает `turn_id`, если не идёт drain и есть квота."""
        with self._lock:
            if self.draining or self.active_count >= max_concurrent:
                return False
            self.active_count += 1
            self.active_turn_ids.add(turn_id)
            return True

    def release_turn(self, turn_id: str) -> None:
        """Освобождает место хода; безопасно при повторном вызове."""
        with self._lock:
            self.active_turn_ids.discard(turn_id)
            if self.active_count > 0:
                self.active_count -= 1

    def begin_drain(self) -> tuple[int, int]:
        """Единая точка линеаризации drain: возвращает `(generation, active_count)`."""
        with self._lock:
            self.draining = True
            self.replenishment_blocked = True
            self.drain_generation += 1
            return self.drain_generation, self.active_count

    def reset(self) -> None:
        """Сбрасывает субконтейнер к начальному состоянию."""
        with self._lock:
            self.active_count = 0
            self.draining = False
            self.drain_generation = 0
            self.replenishment_blocked = False
            self.last_ok_mono = 0.0
            self.active_turn_ids.clear()


@dataclass(slots=True)
class SessionsState:
    """Сессии, in-flight cid и якоря непрерывности (position group `sessions`)."""

    sessions: dict[str, str] = field(default_factory=dict)
    in_flight_cids: set[str] = field(default_factory=set)
    active_cid_owners: dict[str, str] = field(default_factory=dict)
    continuity_anchors: dict[str, str] = field(default_factory=dict)
    done_recovery_aliases: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reset(self) -> None:
        """Сбрасывает все словари/множества сессий под локом."""
        with self._lock:
            self.sessions.clear()
            self.in_flight_cids.clear()
            self.active_cid_owners.clear()
            self.continuity_anchors.clear()
            self.done_recovery_aliases.clear()


@dataclass(slots=True)
class ProbesCacheState:
    """Кэши проб и подписей аутентификации (position group `probes_cache`)."""

    anthropic_probe: dict[str, object] = field(default_factory=dict)
    live_catalog_probe: dict[str, object] = field(default_factory=dict)
    sha_cache: dict[str, str] = field(default_factory=dict)
    auth_signatures: dict[str, str] = field(default_factory=dict)
    cold_flags: dict[str, bool] = field(default_factory=dict)
    effort_fallbacks: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reset(self) -> None:
        """Сбрасывает все кэши проб под локом."""
        with self._lock:
            self.anthropic_probe.clear()
            self.live_catalog_probe.clear()
            self.sha_cache.clear()
            self.auth_signatures.clear()
            self.cold_flags.clear()
            self.effort_fallbacks.clear()


@dataclass(slots=True)
class HygieneImagesState:
    """Гигиена временных каталогов и уведомления (position group `hygiene_images`)."""

    hygiene_runs: int = 0
    image_flag_enabled: bool = False
    image_fallback_enabled: bool = False
    active_img_dirs: set[str] = field(default_factory=set)
    retained_img_dirs: set[str] = field(default_factory=set)
    notices_emitted: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reset(self) -> None:
        """Сбрасывает счётчики и наборы гигиены под локом."""
        with self._lock:
            self.hygiene_runs = 0
            self.image_flag_enabled = False
            self.image_fallback_enabled = False
            self.active_img_dirs.clear()
            self.retained_img_dirs.clear()
            self.notices_emitted = 0


@dataclass(slots=True)
class SupervisorLosslessState:
    """Надзор над процессами и lossless-доставка (position group `supervisor_lossless`)."""

    persistent_pool_pids: set[int] = field(default_factory=set)
    supervisor_pgids: set[int] = field(default_factory=set)
    lossless_delivery_seq: int = 0
    lossless_failures: int = 0
    active_streams: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reset(self) -> None:
        """Сбрасывает счётчики и наборы процессов под локом."""
        with self._lock:
            self.persistent_pool_pids.clear()
            self.supervisor_pgids.clear()
            self.lossless_delivery_seq = 0
            self.lossless_failures = 0
            self.active_streams = 0


class AgyAdapterState:
    """Корневой держатель всех 5 субконтейнеров состояния одного экземпляра адаптера."""

    def __init__(self, instance_id: str, namespace_dir: Path) -> None:
        self.instance_id: str = instance_id
        self.namespace_dir: Path = namespace_dir
        self.admission: AdmissionState = AdmissionState()
        self.sessions: SessionsState = SessionsState()
        self.probes_cache: ProbesCacheState = ProbesCacheState()
        self.hygiene_images: HygieneImagesState = HygieneImagesState()
        self.supervisor_lossless: SupervisorLosslessState = SupervisorLosslessState()
        self.namespace_lock: NamespaceLock = NamespaceLock(namespace_dir)
        self._closed: bool = False

    def acquire_namespace(self) -> None:
        """Берёт эксклюзивный namespace-lock (поднимает `NamespaceLockError` при конфликте)."""
        self.namespace_lock.acquire()

    def release_namespace(self) -> None:
        """Освобождает namespace-lock; безопасно при повторном вызове."""
        self.namespace_lock.release()

    def close(self) -> None:
        """Идемпотентно очищает все субконтейнеры и освобождает namespace-lock."""
        if self._closed:
            return
        self._closed = True
        self.admission.reset()
        self.sessions.reset()
        self.probes_cache.reset()
        self.hygiene_images.reset()
        self.supervisor_lossless.reset()
        self.release_namespace()

    def owner_coverage(self) -> tuple[int, int]:
        """Возвращает `(учтено, всего)` позиций владения — ожидается `(47, 47)`."""
        total = len(STATE_OWNER_POSITIONS)
        covered = sum(1 for _, group in STATE_OWNER_POSITIONS if group in _SUBCONTAINERS)
        return covered, total
