"""Тонкий адаптер demand-driven warm standby pool для резидентного agy (без доступа к _slots)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import logging
import math
from pathlib import Path
import time
from typing import cast

from adapters.stdio_drivers.agy_pool_reasoning import SlotReasoningState, snapshot_preexisting_dbs
from adapters.stdio_drivers.agy_stream_transport import SubprocessWorkerTransport, TransportFactory, WorkerTransport
from core.agy_resident_home import ResidentHomeStore
from core.stdio_resident.standby_pool_fsm import ProfileKey, WarmSlotHandle

__all__ = (
    "BACKEND_ID",
    "AgyStandbyAdapter",
    "AgyWarmHandle",
    "CleanupHomeFn",
    "PrepareFn",
    "build_agy_profile_key",
)

BACKEND_ID = "agy"
_TERMINATE_TIMEOUT_S = 2.0
_LOG = logging.getLogger(__name__)

PrepareFn = Callable[[ProfileKey], tuple[list[str], Mapping[str, str], str | None, Path]]
CleanupHomeFn = Callable[[Path], None]


def _canonical_isolation_digest(axes: tuple[tuple[str, str], ...]) -> str:
    """Вычисляет бесколлизионный SHA-256 дайджест по length-prefixed парам ключ=значение."""
    payload = "".join(f"{len(k)}:{k}={len(v)}:{v};" for k, v in axes)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_agy_profile_key(
    *,
    model: str,
    effort: str,
    owner_hash: str,
    cwd: str,
    home_dir: str,
    isolation_mode: str,
    has_attachments: bool,
    env_digest: str,
    argv_digest: str,
    policy_digest: str,
    review_profile: str = "standard",
    isolation_fingerprint: str = "",
) -> ProfileKey:
    """Строит ProfileKey, учитывая все 10 осей изоляции (нулевое кросс-владение и кросс-политика)."""
    norm_iso = isolation_mode.strip() or "standard"
    att_flag = "1" if has_attachments else "0"
    iso_axis: tuple[tuple[str, str], ...] = (("isolation_fingerprint", isolation_fingerprint),) if isolation_fingerprint else ()
    axes = (
        ("argv_digest", argv_digest),
        ("cwd", cwd),
        ("effort", effort),
        ("env_digest", env_digest),
        ("has_attachments", att_flag),
        ("home_dir", home_dir),
        *iso_axis,
        ("isolation_mode", norm_iso),
        ("model", model),
        ("owner_hash", owner_hash),
        ("policy_digest", policy_digest),
        ("review_profile", review_profile),
    )
    digest = _canonical_isolation_digest(axes)
    att_label = "att" if has_attachments else "noatt"
    return ProfileKey(
        backend_id=BACKEND_ID,
        model=model,
        effort=effort,
        review_profile=review_profile,
        env_digest=digest,
        cwd_class=f"{norm_iso}:{att_label}:{digest[:12]}",
    )


@dataclass(slots=True)
class AgyWarmHandle:
    """Дескриптор прогретого слота agy, привязанный к транспорту и приватному home_dir."""

    transport: WorkerTransport
    home_dir: Path
    key: ProfileKey
    spawn_ms: float
    init_ms: float | None
    claimed: bool = False
    disposed: bool = False
    preexisting_dbs: frozenset[str] | None = None
    snapshot_failed: bool = False


def _unwrap_handle(handle: WarmSlotHandle) -> AgyWarmHandle:
    if not isinstance(handle, AgyWarmHandle):
        raise TypeError("agy_standby_foreign_handle")
    return handle


def _coerce_elapsed_ms(raw: object) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return max(0.0, float(raw))
    return None


class AgyStandbyAdapter:
    """Реализация протокола StandbyAdapter поверх WorkerTransport и ResidentHomeStore."""

    def __init__(
        self,
        prepare_fn: PrepareFn,
        transport_factory: TransportFactory = SubprocessWorkerTransport,
        cleanup_home_fn: CleanupHomeFn | None = None,
        init_timeout_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
        *,
        home_store: ResidentHomeStore | None = None,
    ) -> None:
        self._prepare_fn = prepare_fn
        self._transport_factory = transport_factory
        fallback_cleanup: CleanupHomeFn | None = home_store.remove_slot_home if home_store is not None else None
        self._cleanup_home_fn: CleanupHomeFn | None = cleanup_home_fn if cleanup_home_fn is not None else fallback_cleanup
        self._init_timeout_s = max(0.0, float(init_timeout_s)) if math.isfinite(init_timeout_s) else 5.0
        self._clock = clock

    def _cleanup_home(self, home_dir: Path) -> None:
        if self._cleanup_home_fn is None:
            return
        try:
            self._cleanup_home_fn(home_dir)
        except Exception as exc:
            _LOG.warning("agy_standby_cleanup_home_error err=%s", type(exc).__name__)

    def _await_init(self, transport: WorkerTransport, timeout_s: float) -> float | None:
        wait_fn: object = getattr(transport, "wait_for_pre_stdin_init", None)
        if not callable(wait_fn):
            return None
        eff_timeout = min(timeout_s, self._init_timeout_s) if timeout_s > 0.0 and math.isfinite(timeout_s) else self._init_timeout_s
        raw_res: object = wait_fn(timeout_s=eff_timeout)
        if not isinstance(raw_res, tuple) or len(raw_res) != 2:
            raise RuntimeError("agy_pre_stdin_init_bad_result")
        ok, elapsed = cast("tuple[object, object]", raw_res)
        if not bool(ok):
            raise RuntimeError("agy_pre_stdin_init_failed")
        return _coerce_elapsed_ms(elapsed)

    def spawn_warm(self, profile: ProfileKey, *, timeout_s: float) -> AgyWarmHandle:
        """Подготавливает home_dir, запускает воркер и ждёт pre-stdin init (cleanup при любом сбое)."""
        started = self._clock()
        argv, env, cwd, home_dir = self._prepare_fn(profile)
        try:
            snap_state = SlotReasoningState(home_dir=home_dir)
            snapshot_preexisting_dbs(snap_state)
            transport = self._transport_factory(argv, env, cwd)
        except BaseException:
            self._cleanup_home(home_dir)
            raise
        spawn_ms = max(0.0, (self._clock() - started) * 1000.0)
        handle = AgyWarmHandle(
            transport=transport,
            home_dir=home_dir,
            key=profile,
            spawn_ms=spawn_ms,
            init_ms=None,
            preexisting_dbs=snap_state.preexisting_dbs,
            snapshot_failed=snap_state.snapshot_failed,
        )
        try:
            init_ms = self._await_init(transport, timeout_s)
            if not transport.alive():
                raise RuntimeError("agy_warm_process_exited")
        except BaseException:
            self.dispose(handle)
            raise
        handle.init_ms = init_ms
        return handle

    def is_alive(self, handle: WarmSlotHandle) -> bool:
        """Проверяет, что слот не освобождён и процесс жив."""
        warm = _unwrap_handle(handle)
        return not warm.disposed and warm.transport.alive()

    def claim(self, handle: WarmSlotHandle) -> AgyWarmHandle:
        """Захватывает живой прогретый слот для обслуживания запроса."""
        warm = _unwrap_handle(handle)
        if warm.disposed or not warm.transport.alive():
            raise RuntimeError("agy_standby_handle_dead")
        warm.claimed = True
        return warm

    def dispose(self, handle: WarmSlotHandle) -> None:
        """Идемпотентно завершает группу процессов (PGID) и удаляет приватный home_dir."""
        warm = _unwrap_handle(handle)
        if warm.disposed:
            return
        warm.disposed = True
        try:
            try:
                reaped = warm.transport.terminate_group(timeout_s=_TERMINATE_TIMEOUT_S)
                if not reaped:
                    _LOG.warning("agy_standby_terminate_incomplete pgid=%s", warm.transport.pgid)
            except Exception as exc:
                _LOG.warning("agy_standby_terminate_error err=%s", type(exc).__name__)
                with suppress(Exception):
                    warm.transport.close()
        finally:
            self._cleanup_home(warm.home_dir)

    def rss_mb(self, handle: WarmSlotHandle) -> float:
        """Возвращает текущий RSS группы процессов слота в МиБ (0.0 если слот мёртв)."""
        warm = _unwrap_handle(handle)
        if warm.disposed or not warm.transport.alive():
            return 0.0
        return float(warm.transport.rss_mb())
