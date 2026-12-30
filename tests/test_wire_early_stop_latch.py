from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.stdio_drivers import agy_stream_driver
from adapters.stdio_drivers.agy_pool_session import PoolFrame
from adapters.stdio_drivers.agy_resident_turn import (
    is_slot_early_stop_latched,
    new_early_stop_latch,
    record_slot_early_stop_on_retire,
    slot_epoch_key,
)
from adapters.stdio_drivers.agy_stream_driver import (
    PoolDeps,
    ResidentAgyPool,
    _PoolTurn,
    _Slot,
)
from core.agy_native_early_stop import NATIVE_TOOL_EARLY_STOP_ERR
from core.agy_resident_home import ResidentHomeStore, SlotState
from core.backend_adapter import TurnResult

ENV_FLAG = "BRIDGE_EARLY_STOP_ISOLATION_ENABLED"


@dataclass(frozen=True)
class _FakeKey:
    canonical: str

    def canonical_key(self) -> str:
        return self.canonical


@dataclass
class _FakeTransport:
    alive: bool = True
    pgid: int = 4242

    def is_alive(self) -> bool:
        return self.alive

    def terminate_group(self) -> None:
        self.alive = False


class _FakePoolTurnStream:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.attached_lanes: list[Any] = []
        self.failures: list[tuple[str, str]] = []

    def attach_reasoning_lane(self, lane: Any) -> None:
        self.attached_lanes.append(lane)

    def fail(self, err: str, error_kind: str = "") -> None:
        self.failures.append((err, error_kind))


def _make_pool(tmp_path: Path, *, enabled: bool) -> ResidentAgyPool:
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    deps = PoolDeps(
        base_env={ENV_FLAG: "true" if enabled else "false"},
        source_home=src_dir,
        free_mem_fn=lambda: 80,
        total_mem_fn=lambda: 32768,
    )
    return ResidentAgyPool(
        "fake-agy",
        ResidentHomeStore(tmp_path / "homes"),
        deps=deps,
    )


def _make_slot(
    tmp_path: Path,
    *,
    canonical: str,
    generation: int = 1,
    epoch: int = 3,
    state: SlotState = SlotState.IDLE,
    turns: int = 1,
    spawn_shape_fp: str = "fp-1",
) -> _Slot:
    slot_home = tmp_path / f"slot-g{generation}-e{epoch}"
    slot_home.mkdir(parents=True, exist_ok=True)
    return _Slot(
        key=cast(Any, cast(object, _FakeKey(canonical=canonical))),
        home_dir=slot_home,
        transport=cast(Any, cast(object, _FakeTransport())),
        generation=generation,
        epoch=epoch,
        state=state,
        created_at=0.0,
        last_used_at=0.0,
        turns=turns,
        spawn_shape_fp=spawn_shape_fp,
        reasoning_state=cast(Any, cast(object, SimpleNamespace(active_readers=()))),
        spawn_print_timeout_s=3600,
    )


def _make_turn(fingerprint: str = "fp-1") -> _PoolTurn:
    ctx = SimpleNamespace(
        emulate_tools=False,
        rid="req-1",
        turn_id="req-1",
        model="gemini-4-neon-high",
        target_model="",
        effort="high",
        cwd="",
        print_timeout_s=60,
        safety_cap_s=60.0,
        on_activity=None,
        messages=[{"role": "user", "content": "hi"}],
        prompt="hi",
    )
    turn_policy = SimpleNamespace(
        diagnostics_enabled=False,
        frame_clamp_bytes=65536,
        frame_policy_valid=True,
        resident_frame_clamp_enabled=False,
        accel=SimpleNamespace(
            frame_admission_enabled=False,
            pressure_admission_enabled=False,
        ),
    )
    return _PoolTurn(
        ctx=cast(Any, cast(object, ctx)),
        writer=None,
        fingerprint=fingerprint,
        turn_policy=cast(Any, cast(object, turn_policy)),
        max_frame_bytes=65536,
    )


def test_new_early_stop_latch_initial_state() -> None:
    latch = new_early_stop_latch()
    assert latch.active_count() == 0
    assert latch.retired_count() == 0
    assert latch.is_latched("acct:model:1") is False
    assert latch.record_early_stop("acct:model:1") is False
    assert latch.active_count() == 1
    assert latch.is_latched("acct:model:1") is False
    assert latch.record_early_stop("acct:model:1") is True
    assert latch.is_latched("acct:model:1") is True


def test_slot_epoch_key_formats_canonical_and_epoch(tmp_path: Path) -> None:
    slot = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", epoch=7)
    assert slot_epoch_key(slot.key.canonical_key(), slot.epoch) == "acct-1:gemini-4:high:7"


def test_is_slot_early_stop_latched_flag_on_and_off(tmp_path: Path) -> None:
    slot = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", epoch=3)
    key = slot_epoch_key(slot.key.canonical_key(), slot.epoch)
    pool_on = _make_pool(tmp_path / "on", enabled=True)
    pool_off = _make_pool(tmp_path / "off", enabled=False)

    assert (
        is_slot_early_stop_latched(
            pool_on._early_stop_latch,
            slot.key.canonical_key(),
            slot.epoch,
            pool_on._base_env,
        )
        is False
    )
    assert (
        is_slot_early_stop_latched(
            pool_off._early_stop_latch,
            slot.key.canonical_key(),
            slot.epoch,
            pool_off._base_env,
        )
        is False
    )

    assert pool_on._early_stop_latch.record_early_stop(key) is False
    pool_on._early_stop_latch.retire_epoch(key)
    assert pool_on._early_stop_latch.retired_count() == 1
    assert pool_on._early_stop_latch.active_count() == 0
    assert pool_on._early_stop_latch.is_latched(key) is True
    assert (
        is_slot_early_stop_latched(
            pool_on._early_stop_latch,
            slot.key.canonical_key(),
            slot.epoch,
            pool_on._base_env,
        )
        is True
    )

    assert pool_off._early_stop_latch.record_early_stop(key) is False
    pool_off._early_stop_latch.retire_epoch(key)
    assert pool_off._early_stop_latch.retired_count() == 1
    assert pool_off._early_stop_latch.active_count() == 0
    assert pool_off._early_stop_latch.is_latched(key) is True
    assert (
        is_slot_early_stop_latched(
            pool_off._early_stop_latch,
            slot.key.canonical_key(),
            slot.epoch,
            pool_off._base_env,
        )
        is False
    )


def test_record_slot_early_stop_on_retire_flag_off(tmp_path: Path) -> None:
    pool = _make_pool(tmp_path, enabled=False)
    slot = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", epoch=3)
    key = slot_epoch_key(slot.key.canonical_key(), slot.epoch)
    result = TurnResult(
        state="error",
        rc=1,
        err=NATIVE_TOOL_EARLY_STOP_ERR,
        error_kind=NATIVE_TOOL_EARLY_STOP_ERR,
    )

    latched = record_slot_early_stop_on_retire(
        pool._early_stop_latch,
        slot.key.canonical_key(),
        slot.epoch,
        result,
        pool._base_env,
        logging.getLogger(agy_stream_driver.__name__),
    )
    assert latched is False
    assert pool._early_stop_latch.retired_count() == 0
    assert pool._early_stop_latch.active_count() == 0
    assert pool._early_stop_latch.is_latched(key) is False


@pytest.mark.parametrize(
    "error_kind",
    [None, "timeout", "transport_eof", "client_disconnected"],
)
def test_record_slot_early_stop_on_retire_ignores_non_early_stop_errors(
    tmp_path: Path,
    error_kind: str | None,
) -> None:
    pool = _make_pool(tmp_path, enabled=True)
    slot = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", epoch=3)
    key = slot_epoch_key(slot.key.canonical_key(), slot.epoch)
    result = TurnResult(
        state="error",
        rc=1,
        err=error_kind or "",
        error_kind=error_kind or "",
    )

    latched = record_slot_early_stop_on_retire(
        pool._early_stop_latch,
        slot.key.canonical_key(),
        slot.epoch,
        result,
        pool._base_env,
        logging.getLogger(agy_stream_driver.__name__),
    )
    assert latched is False
    assert pool._early_stop_latch.retired_count() == 0
    assert pool._early_stop_latch.active_count() == 0
    assert pool._early_stop_latch.is_latched(key) is False


def test_record_slot_early_stop_on_retire_records_native_tool_early_stop(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=agy_stream_driver.__name__)
    pool = _make_pool(tmp_path, enabled=True)
    slot = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", epoch=3)
    key = slot_epoch_key(slot.key.canonical_key(), slot.epoch)
    early_stop_result = TurnResult(
        state="error",
        rc=1,
        err=NATIVE_TOOL_EARLY_STOP_ERR,
        error_kind=NATIVE_TOOL_EARLY_STOP_ERR,
    )
    logger = logging.getLogger(agy_stream_driver.__name__)

    first = record_slot_early_stop_on_retire(
        pool._early_stop_latch,
        slot.key.canonical_key(),
        slot.epoch,
        early_stop_result,
        pool._base_env,
        logger,
    )
    assert first is False
    assert pool._early_stop_latch.retired_count() == 1
    assert pool._early_stop_latch.active_count() == 0
    assert pool._early_stop_latch.is_latched(key) is True
    assert "early_stop_latch_recorded" in caplog.text
    assert f"epoch_key={key}" in caplog.text

    slot2 = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", epoch=4)
    key2 = slot_epoch_key(slot2.key.canonical_key(), slot2.epoch)
    assert pool._early_stop_latch.record_early_stop(key2) is False
    second = record_slot_early_stop_on_retire(
        pool._early_stop_latch,
        slot2.key.canonical_key(),
        slot2.epoch,
        early_stop_result,
        pool._base_env,
        logger,
    )
    assert second is True
    assert pool._early_stop_latch.retired_count() == 2
    assert pool._early_stop_latch.active_count() == 0
    assert pool._early_stop_latch.is_latched(key2) is True


def test_acquire_slot_retires_and_respawns_when_latched_and_flag_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _make_pool(tmp_path, enabled=True)
    slot = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", epoch=3)
    fresh_slot = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", generation=2, epoch=4)
    key = slot_epoch_key(slot.key.canonical_key(), slot.epoch)
    pool._early_stop_latch.record_early_stop(key)
    pool._early_stop_latch.retire_epoch(key)
    assert pool._early_stop_latch.retired_count() == 1
    assert pool._early_stop_latch.active_count() == 0
    assert pool._early_stop_latch.is_latched(key) is True

    retired: list[Any] = []

    def _fake_retire(s: Any, *a: Any, **kw: Any) -> bool:
        retired.append(s)
        return True

    def _fake_cold_frame(*a: Any, **kw: Any) -> PoolFrame:
        reason_val = kw.get("reason")
        if isinstance(reason_val, str):
            reason = reason_val
        elif "early_stop_latched" in a:
            reason = "early_stop_latched"
        else:
            reason = "cold_ok"
        return PoolFrame(reason, frame=b'{"cold":1}')

    monkeypatch.setattr(pool, "_retire", _fake_retire)
    monkeypatch.setattr(pool, "_try_reuse_or_evict", lambda *a, **kw: (slot, (), 2))
    monkeypatch.setattr(pool, "_admit_new", lambda *a, **kw: fresh_slot)
    monkeypatch.setattr(agy_stream_driver, "cold_frame", _fake_cold_frame)
    monkeypatch.setattr(
        agy_stream_driver,
        "maybe_plan_cold_chunking",
        lambda *a, **kw: None,
    )

    turn = _make_turn()
    slot_out, action, frame, _floor, _plan = pool._acquire_slot(
        slot.key,
        turn,
        pool._policy,
    )
    assert slot_out is fresh_slot
    assert action == "retire_respawn"
    assert frame.reason == "early_stop_latched"
    assert retired == [slot]

    monkeypatch.setattr(pool, "_try_reuse_or_evict", lambda *a, **kw: (fresh_slot, (), 3))
    monkeypatch.setattr(
        agy_stream_driver,
        "prepare_warm_turn",
        lambda *a, **kw: SimpleNamespace(allowed=True, floor=None, reason="ok"),
    )
    monkeypatch.setattr(
        agy_stream_driver,
        "warm_frame",
        lambda *a, **kw: PoolFrame("warm_ok", frame=b'{"warm":1}'),
    )
    slot_next, action_next, _frame_next, _floor_next, _plan_next = pool._acquire_slot(
        fresh_slot.key,
        turn,
        pool._policy,
    )
    assert slot_next is fresh_slot
    assert action_next == "hit_reuse"
    assert retired == [slot]


def test_acquire_slot_reuses_latched_slot_when_flag_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _make_pool(tmp_path, enabled=False)
    slot = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", epoch=3)
    key = slot_epoch_key(slot.key.canonical_key(), slot.epoch)
    pool._early_stop_latch.record_early_stop(key)
    pool._early_stop_latch.retire_epoch(key)
    assert pool._early_stop_latch.retired_count() == 1
    assert pool._early_stop_latch.active_count() == 0
    assert pool._early_stop_latch.is_latched(key) is True

    retired: list[Any] = []

    def _fake_retire(s: Any, *a: Any, **kw: Any) -> bool:
        retired.append(s)
        return True

    monkeypatch.setattr(pool, "_retire", _fake_retire)
    monkeypatch.setattr(pool, "_try_reuse_or_evict", lambda *a, **kw: (slot, (), 2))
    monkeypatch.setattr(
        agy_stream_driver,
        "prepare_warm_turn",
        lambda *a, **kw: SimpleNamespace(allowed=True, floor=None, reason="ok"),
    )
    monkeypatch.setattr(
        agy_stream_driver,
        "warm_frame",
        lambda *a, **kw: PoolFrame("warm_ok", frame=b'{"warm":1}'),
    )

    turn = _make_turn()
    slot_out, action, _frame, _floor, _plan = pool._acquire_slot(
        slot.key,
        turn,
        pool._policy,
    )
    assert slot_out is slot
    assert action == "hit_reuse"
    assert retired == []


def test_execute_on_slot_records_latch_and_retires_on_early_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=agy_stream_driver.__name__)
    pool = _make_pool(tmp_path, enabled=True)
    canonical = "acct-1:gemini-4:high"
    slot = _make_slot(tmp_path, canonical=canonical, epoch=3)
    early_stop_result = TurnResult(
        state="error",
        rc=1,
        err=NATIVE_TOOL_EARLY_STOP_ERR,
        error_kind=NATIVE_TOOL_EARLY_STOP_ERR,
    )
    retired: list[Any] = []

    def _fake_retire(s: Any, *a: Any, **kw: Any) -> bool:
        retired.append(s)
        return True

    monkeypatch.setattr(pool, "_owns_slot", lambda s, e: True)
    monkeypatch.setattr(pool, "_retire", _fake_retire)
    monkeypatch.setattr(agy_stream_driver, "PoolTurnStream", _FakePoolTurnStream)
    monkeypatch.setattr(
        agy_stream_driver,
        "read_pool_turn",
        lambda *a, **kw: (early_stop_result, False),
    )

    turn = _make_turn()
    res = pool._execute_on_slot(
        slot,
        turn,
        b'{"warm":1}',
        warm_floor=None,
        lane_enabled=False,
    )
    assert res.error_kind == NATIVE_TOOL_EARLY_STOP_ERR
    assert pool._early_stop_latch.retired_count() == 1
    assert pool._early_stop_latch.active_count() == 0
    assert pool._early_stop_latch.is_latched(f"{canonical}:{slot.epoch}") is True
    assert pool._early_stop_latch.is_latched(f"{canonical}:{slot.epoch + 1}") is False
    assert retired == [slot]
    assert "early_stop_latch_recorded" in caplog.text
    assert f"epoch_key={canonical}:{slot.epoch}" in caplog.text


def test_execute_on_slot_records_latch_on_poisoned_lane_early_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=agy_stream_driver.__name__)
    pool = _make_pool(tmp_path, enabled=True)
    canonical = "acct-1:gemini-4:high"
    slot = _make_slot(tmp_path, canonical=canonical, epoch=3)
    early_stop_result = TurnResult(
        state="error",
        rc=1,
        err=NATIVE_TOOL_EARLY_STOP_ERR,
        error_kind=NATIVE_TOOL_EARLY_STOP_ERR,
    )
    fake_lane = SimpleNamespace(retire_required=True, start_warm=lambda: True)
    retired: list[Any] = []

    def _fake_retire(s: Any, *a: Any, **kw: Any) -> bool:
        retired.append(s)
        return True

    monkeypatch.setattr(pool, "_owns_slot", lambda s, e: True)
    monkeypatch.setattr(pool, "_attach_lane", lambda *a, **kw: fake_lane)
    monkeypatch.setattr(pool, "_retire", _fake_retire)
    monkeypatch.setattr(agy_stream_driver, "PoolTurnStream", _FakePoolTurnStream)
    monkeypatch.setattr(
        agy_stream_driver,
        "read_pool_turn",
        lambda *a, **kw: (early_stop_result, True),
    )

    turn = _make_turn()
    res = pool._execute_on_slot(
        slot,
        turn,
        b'{"warm":1}',
        warm_floor=None,
        lane_enabled=True,
    )
    assert res.error_kind == NATIVE_TOOL_EARLY_STOP_ERR
    assert pool._early_stop_latch.retired_count() == 1
    assert pool._early_stop_latch.active_count() == 0
    assert pool._early_stop_latch.is_latched(f"{canonical}:{slot.epoch}") is True
    assert pool._early_stop_latch.is_latched(f"{canonical}:{slot.epoch + 1}") is False
    assert retired == [slot]
    assert "early_stop_latch_recorded" in caplog.text
    assert f"epoch_key={canonical}:{slot.epoch}" in caplog.text


def test_execute_on_slot_healthy_turn_does_not_latch_or_retire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _make_pool(tmp_path, enabled=True)
    slot = _make_slot(tmp_path, canonical="acct-1:gemini-4:high", epoch=3)
    ok_result = TurnResult(state="ok", rc=0, text="ok")
    retired: list[Any] = []

    def _fake_retire(s: Any, *a: Any, **kw: Any) -> bool:
        retired.append(s)
        return True

    monkeypatch.setattr(pool, "_owns_slot", lambda s, e: True)
    monkeypatch.setattr(pool, "_retire", _fake_retire)
    monkeypatch.setattr(pool, "_release", lambda *a, **kw: (True, False, ""))
    monkeypatch.setattr(agy_stream_driver, "PoolTurnStream", _FakePoolTurnStream)
    monkeypatch.setattr(agy_stream_driver, "checkpoint_for", lambda *a, **kw: object())
    monkeypatch.setattr(
        agy_stream_driver,
        "read_pool_turn",
        lambda *a, **kw: (ok_result, True),
    )

    turn = _make_turn()
    res = pool._execute_on_slot(
        slot,
        turn,
        b'{"warm":1}',
        warm_floor=None,
        lane_enabled=False,
    )
    assert res.state == "ok"
    assert pool._early_stop_latch.retired_count() == 0
    assert pool._early_stop_latch.active_count() == 0
    assert retired == []


def test_finish_teardown_does_not_touch_early_stop_latch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _make_pool(tmp_path, enabled=True)
    canonical = "acct-1:gemini-4:high"
    slot = _make_slot(tmp_path, canonical=canonical, epoch=3)
    slot.teardown_started = True
    slot.retired = True
    slot.reap_released = False
    pool._reaping_count = 1
    retired_key = slot_epoch_key(canonical, 2)
    assert pool._early_stop_latch.record_early_stop(retired_key) is False
    pool._early_stop_latch.retire_epoch(retired_key)
    key = slot_epoch_key(canonical, slot.epoch)
    assert pool._early_stop_latch.record_early_stop(key) is False
    assert pool._early_stop_latch.active_count() == 1
    assert pool._early_stop_latch.retired_count() == 1
    assert pool._early_stop_latch.is_latched(retired_key) is True
    assert pool._early_stop_latch.is_latched(key) is False

    def _fake_reap_slot(target: Any, *, ownership_ok: bool) -> Any:
        assert ownership_ok is True
        target.on_complete(True)
        return SimpleNamespace(emit_lock_acquired=True, can_remove_home=True)

    monkeypatch.setattr(agy_stream_driver, "reap_slot", _fake_reap_slot)
    assert pool._finish_teardown(slot) is True
    assert slot.reap_released is True
    assert pool._reaping_count == 0
    assert pool._early_stop_latch.active_count() == 1
    assert pool._early_stop_latch.retired_count() == 1
    assert pool._early_stop_latch.is_latched(retired_key) is True
    assert pool._early_stop_latch.is_latched(key) is False


def test_agy_stream_driver_line_cap() -> None:
    driver_file = agy_stream_driver.__file__
    assert driver_file is not None
    line_count = len(Path(driver_file).read_text(encoding="utf-8").splitlines())
    assert line_count <= 299
