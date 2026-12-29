from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from time import monotonic, sleep

import pytest

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_wiring import DefaultPoolStandby
from adapters.stdio_drivers.agy_slot_factory import (
    SlotCreateRequest,
    SlotFactoryDeps,
    create_agy_slot,
)
from core.agy_resident_home import PoolPolicy, ResidentAffinityKey, ResidentHomeStore
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext
from core.telemetry_log_wiring import RESIDENT_INFO_LOGGERS
from core.stdio_resident.pressure_admission import PressureAdmissionRegistry
from core.stdio_resident.resident_accel_policy import ResidentAccelPolicy


class _FakeTransport:
    pgid: int = 4242

    def alive(self) -> bool:
        return True

    def rss_mb(self) -> int:
        return 0

    def write_frame(
        self,
        data: bytes,
        *,
        timeout_s: float = 10.0,
        cancel_fn: Callable[[], bool] | None = None,
    ) -> None:
        del data, timeout_s, cancel_fn

    def iter_chunks(
        self,
        timeout_s: float,
        *,
        cancel_fn: Callable[[], bool] | None = None,
    ) -> Iterator[bytes]:
        del timeout_s, cancel_fn
        return iter(())

    def terminate_group(self, timeout_s: float) -> bool:
        del timeout_s
        return True

    def close(self) -> None:
        return None

    def wait_for_pre_stdin_init(self, timeout_s: float = 5.0) -> tuple[bool, float]:
        del timeout_s
        return (True, 1.0)


def _spawn(*_args: object, **_kwargs: object) -> _FakeTransport:
    return _FakeTransport()


def _prepare_src_home(tmp_path: Path) -> Path:
    src_home = tmp_path / "src_home"
    gemini_dir = src_home / ".gemini"
    gemini_dir.mkdir(parents=True)
    (gemini_dir / "projects.json").write_text("{}", encoding="utf-8")
    return src_home


def _build_harness(tmp_path: Path) -> tuple[SlotFactoryDeps, DefaultPoolStandby]:
    src_home = _prepare_src_home(tmp_path)
    store = ResidentHomeStore(tmp_path / "pool")
    driver = AgyStreamJsonDriver()
    admission = PressureAdmissionRegistry()
    standby = DefaultPoolStandby(
        store,
        driver,
        lambda: src_home,
        admission=admission,
        transport_factory=_spawn,
    )
    deps = SlotFactoryDeps(
        home_store=store,
        driver=driver,
        base_env={"HOME": str(tmp_path)},
        source_home=src_home,
        transport_factory=_spawn,
        clock=monotonic,
        standby_runtime=standby,
        admission=admission,
        pool_policy=PoolPolicy(),
    )
    return deps, standby


def test_standby_register_spec_before_claim_no_lookup_error(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    deps, standby = _build_harness(tmp_path)
    key = ResidentAffinityKey("owner", "session", "gemini-helium", "high", "standard")
    ctx = TurnContext(model="gemini-helium", prompt="hi", effort="high", cwd=str(tmp_path))
    accel = ResidentAccelPolicy(demand_standby_enabled=True, pressure_admission_enabled=True)
    turn_policy = AgyTurnPolicy(accel=accel)
    events: list[str] = []
    orig_reg = standby.register_spec
    orig_claim = standby.claim

    def _trace_reg(pk, **kw):
        events.append("register")
        return orig_reg(pk, **kw)

    def _trace_claim(pk, accel_obj, **kw):
        assert events and events[0] == "register", f"claim called before register_spec: {events}"
        assert pk in standby._specs
        events.append("claim")
        return orig_claim(pk, accel_obj, **kw)

    standby.register_spec = _trace_reg  # type: ignore[method-assign]
    standby.claim = _trace_claim  # type: ignore[method-assign]
    try:
        with caplog.at_level(logging.WARNING):
            req1 = SlotCreateRequest(key, ctx, 1, "fp", 30, turn_policy, 32768, 80, 0)
            out1 = create_agy_slot(deps, req1)
            assert out1 is not None
            assert out1.standby_hit is False
            assert events[:2] == ["register", "claim"]
            deadline = monotonic() + 2.0
            while standby.stats().live_standby_slots < 1 and monotonic() < deadline:
                sleep(0.01)
            assert standby.stats().live_standby_slots == 1
            assert "LookupError" not in caplog.text
            req2 = SlotCreateRequest(key, ctx, 2, "fp", 30, turn_policy, 32768, 80, 0)
            out2 = create_agy_slot(deps, req2)
            assert out2 is not None
            assert out2.standby_hit is True
            assert "LookupError" not in caplog.text
    finally:
        standby.drain_and_shutdown()


def test_telemetry_log_wiring_includes_timing_and_phase_span() -> None:
    assert "adapters.stdio_drivers.agy_pool_session" in RESIDENT_INFO_LOGGERS
    assert "core.turn_phase_span" in RESIDENT_INFO_LOGGERS
