"""Штатное (без DI) подключение admission-реестра и demand-standby к ResidentAgyPool."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from adapters.stdio_drivers import agy_slot_factory as slots
from adapters.stdio_drivers.agy_pool_reap import xdg_env
from adapters.stdio_drivers.agy_demand_standby_adapter import AgyStandbyAdapter
from adapters.stdio_drivers.agy_stream_transport import SubprocessWorkerTransport
from core.stdio_resident.pressure_admission import PressureAdmissionRegistry
from core.stdio_resident.resident_accel_policy import ResidentAccelPolicy
from core.stdio_resident.standby_runtime import StandbyRuntime

if TYPE_CHECKING:
    from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
    from adapters.stdio_drivers.agy_demand_standby_adapter import TransportFactory
    from core.agy_resident_home import ResidentAffinityKey, ResidentHomeStore
    from core.stdio_resident.standby_runtime import ProfileKey, StandbyRuntimeStats


@dataclass(frozen=True)
class _PreparedSpec:
    """Снимок параметров запуска, необходимый для прогрева standby-слота."""

    key: ResidentAffinityKey
    argv: tuple[str, ...]
    env_base: dict[str, str]
    fwd_env: dict[str, str]
    cwd: str | None
    gen: int


@runtime_checkable
class _Drainable(Protocol):
    def drain_and_shutdown(self) -> object: ...


class DefaultPoolStandby:
    """Адаптер StandbyRuntime поверх ResidentAgyPool с изоляцией HOME каждого слота."""

    def __init__(
        self,
        home_store: ResidentHomeStore,
        driver: AgyStreamJsonDriver,
        source_home_fn: Callable[[], Path],
        admission: PressureAdmissionRegistry | None = None,
        transport_factory: TransportFactory | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._home_store = home_store
        self._driver = driver
        self._source_home_fn = source_home_fn
        self._lock = threading.Lock()
        self._specs: dict[ProfileKey, _PreparedSpec] = {}
        self._gen_seq = 0
        adapter = AgyStandbyAdapter(
            self.prepare_fn,
            transport_factory=transport_factory or SubprocessWorkerTransport,
            clock=clock,
            home_store=home_store,
        )
        self._runtime = StandbyRuntime({"agy": adapter}, admission=admission, clock=clock)

    def register_spec(
        self,
        pk: ProfileKey,
        *,
        key: ResidentAffinityKey,
        argv: Sequence[str],
        env_base: Mapping[str, str] | None,
        fwd_env: Mapping[str, str],
        cwd: str | None,
        gen: int,
    ) -> None:
        spec = _PreparedSpec(
            key=key,
            argv=tuple(argv),
            env_base=dict(env_base) if env_base is not None else {},
            fwd_env=dict(fwd_env),
            cwd=cwd,
            gen=gen,
        )
        with self._lock:
            self._specs[pk] = spec
            if gen > self._gen_seq:
                self._gen_seq = gen

    def prepare_fn(
        self,
        pk: ProfileKey,
    ) -> tuple[list[str], Mapping[str, str], str | None, Path]:
        with self._lock:
            spec = self._specs.get(pk)
            if spec is None:
                raise LookupError(f"standby profile spec not registered: {pk!r}")
            self._gen_seq = max(self._gen_seq, spec.gen) + 1
            gen = self._gen_seq
        home_dir = self._home_store.prepare_slot_home(spec.key, gen, self._source_home_fn())
        try:
            merged = {**spec.env_base, **spec.fwd_env, **xdg_env(home_dir)}
            env = self._driver.build_env(merged)
            return list(spec.argv), env, spec.cwd or None, home_dir
        except Exception:
            try:
                self._home_store.remove_slot_home(home_dir)
            except OSError:
                pass
            raise

    def claim(
        self,
        profile_key: ProfileKey,
        accel: object,
        *,
        session_key: str,
        policy_digest: str,
    ) -> object:
        if not isinstance(accel, ResidentAccelPolicy):
            return None
        return self._runtime.claim(
            profile_key,
            accel,
            session_key=session_key,
            policy_digest=policy_digest,
        )

    def release_claimed(self, slot_id: str, *, success: bool = True) -> None:
        self._runtime.release_claimed(slot_id, success=success)

    def submit_demand(
        self,
        profile_key: ProfileKey,
        accel: object,
        *,
        policy_digest: str,
    ) -> object:
        if not isinstance(accel, ResidentAccelPolicy):
            return False
        return self._runtime.submit_demand(
            profile_key,
            accel,
            policy_digest=policy_digest,
        )

    def sync_policy(
        self,
        accel: ResidentAccelPolicy,
        policy_digest: str | None = None,
    ) -> bool:
        return self._runtime.sync_policy(accel, policy_digest)

    def drain_and_shutdown(self, timeout_s: float = 2.0) -> None:
        self._runtime.drain_and_shutdown(timeout_s=timeout_s)

    def stats(self) -> StandbyRuntimeStats:
        return self._runtime.stats()


def build_default_pool_runtime(
    home_store: ResidentHomeStore,
    driver: AgyStreamJsonDriver,
    source_home_fn: Callable[[], Path],
    admission: PressureAdmissionRegistry | slots.PressureAdmissionRegistry | None = None,
    standby_runtime: slots.StandbyRuntime | None = None,
    transport_factory: TransportFactory | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[
    PressureAdmissionRegistry | slots.PressureAdmissionRegistry,
    slots.StandbyRuntime,
    bool,
]:
    """Собирает admission-реестр и standby-рантайм без обязательного DI."""
    resolved_admission: PressureAdmissionRegistry | slots.PressureAdmissionRegistry = (
        admission if admission is not None else PressureAdmissionRegistry()
    )
    if standby_runtime is not None:
        return resolved_admission, standby_runtime, False
    standby_admission = (
        resolved_admission
        if isinstance(resolved_admission, PressureAdmissionRegistry)
        else None
    )
    owned_standby = DefaultPoolStandby(
        home_store=home_store,
        driver=driver,
        source_home_fn=source_home_fn,
        admission=standby_admission,
        transport_factory=transport_factory,
        clock=clock,
    )
    return resolved_admission, owned_standby, True


def drain_owned_standby(runtime: object, owned: bool) -> None:
    """Останавливает standby-рантайм, только если им владеет пул."""
    if owned and isinstance(runtime, _Drainable):
        runtime.drain_and_shutdown()
