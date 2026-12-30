from __future__ import annotations

from pathlib import Path
from typing import cast

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_wiring import DefaultPoolStandby
from adapters.stdio_drivers.agy_slot_factory import StandbyRuntime as SlotFactoryStandbyRuntime
from core.agy_resident_home import ResidentHomeStore
from core.stdio_resident.standby_runtime import StandbyRuntime


class _FakeStandbyRuntime:
    def __init__(self) -> None:
        self.released: list[tuple[str, bool]] = []

    def release_claimed(self, slot_id: str, *, success: bool = True) -> None:
        self.released.append((slot_id, success))


def _make_standby(tmp_path: Path) -> tuple[DefaultPoolStandby, _FakeStandbyRuntime]:
    standby = DefaultPoolStandby(
        home_store=ResidentHomeStore(tmp_path / "pool"),
        driver=AgyStreamJsonDriver(),
        source_home_fn=lambda: tmp_path / "src_home",
    )
    fake_runtime = _FakeStandbyRuntime()
    standby._runtime = cast(StandbyRuntime, cast(object, fake_runtime))
    return standby, fake_runtime


def test_default_pool_standby_exposes_release_claimed_contract(tmp_path: Path) -> None:
    standby, _ = _make_standby(tmp_path)

    assert hasattr(standby, "release_claimed")
    assert callable(standby.release_claimed)
    assert isinstance(standby, SlotFactoryStandbyRuntime)


def test_release_claimed_forwards_default_and_explicit_success(tmp_path: Path) -> None:
    standby, fake_runtime = _make_standby(tmp_path)

    standby.release_claimed("slot-default")
    standby.release_claimed("slot-ok", success=True)
    standby.release_claimed("slot-fail", success=False)

    assert fake_runtime.released == [
        ("slot-default", True),
        ("slot-ok", True),
        ("slot-fail", False),
    ]


def test_release_claimed_matches_stream_driver_and_slot_factory_call_shapes(
    tmp_path: Path,
) -> None:
    standby, fake_runtime = _make_standby(tmp_path)

    for standby_id, retired in (("stream-active", False), ("stream-retired", True)):
        standby.release_claimed(standby_id, success=not retired)

    raw_sid = "factory-unusable"
    standby.release_claimed(raw_sid, success=False)

    assert fake_runtime.released == [
        ("stream-active", True),
        ("stream-retired", False),
        ("factory-unusable", False),
    ]
