from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import create_autospec

import pytest

from adapters.stdio_drivers.agy_demand_standby_adapter import (
    AgyStandbyAdapter,
    AgyWarmHandle,
)
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_reasoning import (
    PoolReasoningLane,
    SlotReasoningState,
)
from adapters.stdio_drivers.agy_pool_wiring import DefaultPoolStandby
from adapters.stdio_drivers.agy_slot_factory import (
    SlotCreateRequest,
    SlotFactoryDeps,
    create_agy_slot,
)
from core.agy_reasoning_flags import SqliteReasoningFlagDecision
from core.agy_resident_home import PoolPolicy, ResidentAffinityKey, ResidentHomeStore
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext
from core.stdio_resident.pressure_admission import PressureAdmissionRegistry
from core.stdio_resident.resident_accel_policy import ResidentAccelPolicy
from core.stdio_resident.standby_pool_fsm import ProfileKey

_CID = "11111111-1111-4111-8111-111111111111"
_DB_NAME = f"{_CID}.db"
_CONV_DIR = Path(".gemini/antigravity-cli/conversations")
_ENABLED = SqliteReasoningFlagDecision(
    enabled=True,
    reason="enabled",
    mode="active",
    json_enabled=True,
    env_permits=True,
)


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
        return True, 1.0


def _create_db(home_dir: Path) -> None:
    conv_dir = home_dir / _CONV_DIR
    conv_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(conv_dir / _DB_NAME)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS steps (id INTEGER PRIMARY KEY)")
        db.commit()


def _spawn(*_args: object, **_kwargs: object) -> _FakeTransport:
    return _FakeTransport()


def _spawn_with_db(
    argv: object,
    env: Mapping[str, str],
    cwd: object,
) -> _FakeTransport:
    del argv, cwd
    _create_db(Path(env["HOME"]))
    return _FakeTransport()


def _prepare_src_home(tmp_path: Path) -> Path:
    src_home = tmp_path / "src_home"
    gemini_dir = src_home / ".gemini"
    gemini_dir.mkdir(parents=True)
    (gemini_dir / "projects.json").write_text("{}", encoding="utf-8")
    return src_home


def _build_harness(
    tmp_path: Path,
    *,
    standby: DefaultPoolStandby | None = None,
) -> tuple[SlotFactoryDeps, DefaultPoolStandby]:
    src_home = _prepare_src_home(tmp_path)
    store = ResidentHomeStore(tmp_path / "pool")
    driver = AgyStreamJsonDriver()
    admission = PressureAdmissionRegistry()
    if standby is None:
        standby = DefaultPoolStandby(
            store,
            driver,
            lambda: src_home,
            admission=admission,
            transport_factory=_spawn_with_db,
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


def _request(tmp_path: Path, gen: int) -> SlotCreateRequest:
    key = ResidentAffinityKey("owner", "session", "gemini-helium", "high", "standard")
    ctx = TurnContext(
        model="gemini-helium",
        prompt="hi",
        effort="high",
        cwd=str(tmp_path),
    )
    accel = ResidentAccelPolicy(
        demand_standby_enabled=True,
        pressure_admission_enabled=True,
    )
    turn_policy = AgyTurnPolicy(accel=accel)
    return SlotCreateRequest(key, ctx, gen, "fp", 30, turn_policy, 32768, 80, 0)


def _stub_hit(
    tmp_path: Path,
    claim: Callable[[ProfileKey], AgyWarmHandle | _FakeTransport],
) -> SlotReasoningState:
    def _claim(
        pk: ProfileKey,
        *_args: object,
        **_kwargs: object,
    ) -> AgyWarmHandle | _FakeTransport:
        return claim(pk)

    standby = create_autospec(DefaultPoolStandby, instance=True)
    standby.claim.side_effect = _claim
    standby.submit_demand.return_value = False
    deps, _ = _build_harness(tmp_path, standby=standby)
    out = create_agy_slot(deps, _request(tmp_path, gen=1))
    assert out is not None
    assert out.standby_hit is True
    assert out.reasoning_state is not None
    return out.reasoning_state


def _assert_cold_arm(
    state: SlotReasoningState,
    caplog: pytest.LogCaptureFixture,
    *,
    expect_active: bool,
) -> None:
    lane = PoolReasoningLane(
        state,
        epoch=1,
        on_emit=lambda _t: True,
        policy_eval=lambda: _ENABLED,
    )
    try:
        with caplog.at_level(logging.INFO, logger="adapters.stdio_drivers.agy_pool_eligibility"):
            lane.observe_control_line("", {"type": "init", "conversation_id": _CID})
        if expect_active:
            assert lane.active is True
            assert state.lane_poisoned is False
            assert "cold_arm_failed" not in caplog.text
        else:
            assert state.lane_poisoned is True
            assert lane.active is False
            assert "cold_arm_failed" in caplog.text
    finally:
        if lane.runner is not None:
            lane.runner.stop_and_drain(allow_final_drain=False)


def test_standby_hit_preserves_pre_spawn_snapshot_and_avoids_cold_arm_failed(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    deps, standby = _build_harness(tmp_path)
    try:
        out1 = create_agy_slot(deps, _request(tmp_path, gen=1))
        assert out1 is not None
        assert out1.standby_hit is False

        deadline = monotonic() + 2.0
        while monotonic() < deadline:
            pool_slots = list(standby._runtime._pool._slots.values())
            if any(rec.state.value == "ready" for rec in pool_slots):
                break
            sleep(0.01)
        assert standby.stats().live_standby_slots == 1

        out2 = create_agy_slot(deps, _request(tmp_path, gen=2))
        assert out2 is not None
        assert out2.standby_hit is True
        state = out2.reasoning_state
        assert state is not None
        assert state.home_dir is not None
        assert (Path(state.home_dir) / _CONV_DIR / _DB_NAME).is_file()
        assert state.preexisting_dbs == frozenset()
        assert state.snapshot_failed is False
        _assert_cold_arm(state, caplog, expect_active=True)
    finally:
        standby.drain_and_shutdown()


def test_standby_preexisting_db_before_spawn_still_rejected(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    home_dir = tmp_path / "warm_home"
    pk: ProfileKey = create_autospec(ProfileKey, instance=True)

    def _prepare(
        _key: ProfileKey,
    ) -> tuple[list[str], dict[str, str], str, Path]:
        _create_db(home_dir)
        return ["agy"], {"HOME": str(home_dir)}, str(tmp_path), home_dir

    adapter = AgyStandbyAdapter(
        _prepare,
        transport_factory=_spawn,
        clock=monotonic,
    )
    handle = adapter.spawn_warm(pk, timeout_s=5.0)
    assert handle is not None
    assert handle.preexisting_dbs == frozenset([_DB_NAME])
    assert handle.snapshot_failed is False

    state = SlotReasoningState(
        home_dir=home_dir,
        preexisting_dbs=handle.preexisting_dbs,
        snapshot_failed=handle.snapshot_failed,
    )
    _assert_cold_arm(state, caplog, expect_active=False)


def test_standby_snapshot_failed_propagates_fail_closed(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    home_dir = tmp_path / "warm_home"
    _create_db(home_dir)

    def _claim(pk: ProfileKey) -> AgyWarmHandle:
        return AgyWarmHandle(
            transport=_FakeTransport(),
            home_dir=home_dir,
            key=pk,
            spawn_ms=1.0,
            init_ms=1.0,
            preexisting_dbs=None,
            snapshot_failed=True,
        )

    state = _stub_hit(tmp_path, _claim)
    assert state.snapshot_failed is True
    assert state.preexisting_dbs is None
    _assert_cold_arm(state, caplog, expect_active=False)


def test_standby_legacy_bare_transport_mock_still_works(tmp_path: Path) -> None:
    def _claim(_pk: ProfileKey) -> _FakeTransport:
        return _FakeTransport()

    state = _stub_hit(tmp_path, _claim)
    assert state.preexisting_dbs is None
    assert state.snapshot_failed is False
