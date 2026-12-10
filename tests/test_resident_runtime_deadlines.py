"""Tests for Wave 5 resident_runtime deadlines wiring and trusted snapshots."""

from __future__ import annotations

import socket
import subprocess
from collections.abc import Callable, Iterator
from typing import Any, NoReturn, cast

import pytest

from core.first_progress_policy import FirstProgressSnapshot
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
from core.stdio_resident.runtime_types import ResidentTurnOptions
from core.stdio_resident.turn_deadlines import (
    DEFAULT_FIRST_PROGRESS_TIMEOUT_S,
    _resolve_deadlines,
    _TurnDeadlines,
)
from core.timeout_ladder import ActivityKind


@pytest.fixture(autouse=True)
def _forbid_io_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: object, **_kw: object) -> NoReturn:
        raise AssertionError("network/subprocess I/O is forbidden in T-ISO tests")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)


def _snapshot(
    *, enabled: bool, header_override_s: float | None
) -> FirstProgressSnapshot:
    """Build the snapshot fields consumed here without depending on other metadata."""
    snapshot = object.__new__(FirstProgressSnapshot)
    object.__setattr__(snapshot, "enabled", enabled)
    object.__setattr__(snapshot, "header_override_s", header_override_s)
    return snapshot


def test_driver_chunks_attaches_turn_deadlines_for_codex_and_generic_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_ctx: list[dict[str, object]] = []

    def _fake_stream(
        _driver: object,
        _handle: object,
        _envelope: object,
        ctx: dict[str, object],
        on_dispatched: Callable[[], None],
    ) -> Iterator[object]:
        captured_ctx.append(ctx)
        on_dispatched()
        return iter(())

    monkeypatch.setattr(
        "core.stdio_resident.resident_runtime.stream_driver_turn",
        _fake_stream,
    )

    for agent_name in ("codex", "generic-agent"):
        rt = cast(Any, ResidentBridgeRuntime.__new__(ResidentBridgeRuntime))
        rt._config = StdioPoolConfig()
        rt._driver = object()
        state: Any = type(
            "_State",
            (),
            {
                "plan": type("_Plan", (), {"prompt_to_send": "hi"})(),
                "options": ResidentTurnOptions(argv_builder=lambda: ["echo"]),
                "slot": type("_Slot", (), {"handle": object()})(),
                "envelope": type("_Env", (), {"agent": agent_name})(),
                "dispatched": False,
            },
        )()
        list(rt._driver_chunks(state))
        assert state.dispatched is True

    assert len(captured_ctx) == 2
    for ctx in captured_ctx:
        dl = ctx["deadlines"]
        assert isinstance(dl, _TurnDeadlines)
        assert dl.first_progress_deadline - dl.safety_deadline <= 0.0
        assert dl.idle_s == pytest.approx(StdioPoolConfig.turn_idle_timeout_s)
        assert dl.first_progress_deadline > DEFAULT_FIRST_PROGRESS_TIMEOUT_S - 10.0


@pytest.mark.parametrize("ladder_enabled", ["0", "1"])
def test_missing_or_disabled_snapshot_preserves_baseline(ladder_enabled: str) -> None:
    now = 100.0
    env = {"BRIDGE_TIMEOUT_LADDER_ENABLED": ladder_enabled}
    cfg = StdioPoolConfig()
    baseline = _resolve_deadlines(cfg, {}, now, environ=env)
    disabled = _resolve_deadlines(
        cfg,
        {
            "first_progress_snapshot": _snapshot(
                enabled=False,
                header_override_s=56.5,
            )
        },
        now,
        environ=env,
    )

    assert disabled.first_progress_deadline == baseline.first_progress_deadline
    assert disabled.safety_deadline == baseline.safety_deadline
    assert disabled.idle_s == baseline.idle_s
    assert disabled.idle_deadline == baseline.idle_deadline
    if ladder_enabled == "0":
        assert baseline.first_progress_deadline == now + 840.0


@pytest.mark.parametrize("ladder_enabled", ["0", "1"])
def test_trusted_snapshot_changes_only_first_progress(ladder_enabled: str) -> None:
    now = 100.0
    env = {"BRIDGE_TIMEOUT_LADDER_ENABLED": ladder_enabled}
    cfg = StdioPoolConfig()
    baseline = _resolve_deadlines(cfg, {}, now, environ=env)
    deadlines = _resolve_deadlines(
        cfg,
        {
            "first_progress_snapshot": _snapshot(
                enabled=True,
                header_override_s=56.5,
            )
        },
        now,
        environ=env,
    )

    assert deadlines.first_progress_deadline == now + 56.5
    delta_cap = deadlines.safety_deadline - baseline.safety_deadline
    delta_idle = deadlines.idle_s - baseline.idle_s
    assert delta_cap == 0.0
    assert delta_idle == 0.0
    assert deadlines.idle_deadline == baseline.idle_deadline
    assert deadlines.next_timeout(now) == 56.5


@pytest.mark.parametrize("ladder_enabled", ["0", "1"])
def test_trusted_snapshot_is_clamped_to_explicit_cap(ladder_enabled: str) -> None:
    now = 100.0
    env = {"BRIDGE_TIMEOUT_LADDER_ENABLED": ladder_enabled}
    cfg = StdioPoolConfig()
    baseline = _resolve_deadlines(cfg, {"safety_cap_s": 900.0}, now, environ=env)
    deadlines = _resolve_deadlines(
        cfg,
        {
            "safety_cap_s": 900.0,
            "first_progress_snapshot": _snapshot(
                enabled=True,
                header_override_s=1200.0,
            ),
        },
        now,
        environ=env,
    )

    assert deadlines.first_progress_deadline == now + 900.0
    assert deadlines.safety_deadline == baseline.safety_deadline == now + 900.0
    assert deadlines.idle_s == baseline.idle_s
    assert deadlines.idle_deadline == baseline.idle_deadline
    assert deadlines.next_timeout(now) == 900.0


@pytest.mark.parametrize("ladder_enabled", ["0", "1"])
def test_trusted_snapshot_does_not_increase_implicit_cap(ladder_enabled: str) -> None:
    now = 100.0
    env = {"BRIDGE_TIMEOUT_LADDER_ENABLED": ladder_enabled}
    cfg = StdioPoolConfig()
    baseline = _resolve_deadlines(cfg, {}, now, environ=env)
    override_s = baseline.safety_deadline - now + 1200.0
    deadlines = _resolve_deadlines(
        cfg,
        {
            "first_progress_snapshot": _snapshot(
                enabled=True,
                header_override_s=override_s,
            )
        },
        now,
        environ=env,
    )

    assert deadlines.first_progress_deadline == baseline.safety_deadline
    assert deadlines.safety_deadline == baseline.safety_deadline
    assert deadlines.idle_s == baseline.idle_s
    assert deadlines.idle_deadline == baseline.idle_deadline


@pytest.mark.parametrize("ladder_enabled", ["0", "1"])
def test_untrusted_snapshot_mapping_preserves_baseline(ladder_enabled: str) -> None:
    now = 100.0
    env = {"BRIDGE_TIMEOUT_LADDER_ENABLED": ladder_enabled}
    cfg = StdioPoolConfig()
    baseline = _resolve_deadlines(cfg, {}, now, environ=env)
    deadlines = _resolve_deadlines(
        cfg,
        {"first_progress_snapshot": {"enabled": True, "header_override_s": 56.5}},
        now,
        environ=env,
    )

    assert deadlines.first_progress_deadline == baseline.first_progress_deadline
    assert deadlines.safety_deadline == baseline.safety_deadline
    assert deadlines.idle_s == baseline.idle_s
    assert deadlines.idle_deadline == baseline.idle_deadline


@pytest.mark.parametrize("ladder_enabled", ["0", "1"])
@pytest.mark.parametrize(
    "override_s",
    [None, 0.0, -1.0, float("inf"), float("-inf"), float("nan")],
)
def test_invalid_trusted_override_preserves_baseline(
    ladder_enabled: str,
    override_s: float | None,
) -> None:
    now = 100.0
    env = {"BRIDGE_TIMEOUT_LADDER_ENABLED": ladder_enabled}
    cfg = StdioPoolConfig()
    baseline = _resolve_deadlines(cfg, {}, now, environ=env)
    deadlines = _resolve_deadlines(
        cfg,
        {
            "first_progress_snapshot": _snapshot(
                enabled=True,
                header_override_s=override_s,
            )
        },
        now,
        environ=env,
    )

    assert deadlines.first_progress_deadline == baseline.first_progress_deadline
    assert deadlines.safety_deadline == baseline.safety_deadline
    assert deadlines.idle_s == baseline.idle_s
    assert deadlines.idle_deadline == baseline.idle_deadline


@pytest.mark.parametrize("ladder_enabled", ["0", "1"])
@pytest.mark.parametrize(
    "progress_kind",
    [ActivityKind.CONTENT, ActivityKind.REASONING, ActivityKind.TOOL_CALLS],
)
def test_keepalive_does_not_extend_idle_but_useful_progress_does(
    ladder_enabled: str,
    progress_kind: ActivityKind,
) -> None:
    now = 100.0
    deadlines = _resolve_deadlines(
        StdioPoolConfig(),
        {
            "turn_idle_timeout_s": 30.0,
            "first_progress_timeout_s": 60.0,
            "safety_cap_s": 900.0,
            "first_progress_snapshot": _snapshot(
                enabled=True,
                header_override_s=56.5,
            ),
        },
        now,
        environ={"BRIDGE_TIMEOUT_LADDER_ENABLED": ladder_enabled},
    )
    initial_idle_deadline = deadlines.idle_deadline

    deadlines.record_useful(now + 5.0, ActivityKind.KEEPALIVE)

    assert deadlines.idle_deadline == initial_idle_deadline
    assert deadlines.has_progress is False
    assert deadlines.next_timeout(now + 5.0) == 51.5

    deadlines.record_useful(now + 10.0, progress_kind)

    assert deadlines.has_progress is True
    if ladder_enabled == "1":
        assert deadlines.idle_deadline == deadlines.first_progress_deadline
        deadlines.record_useful(now + 40.0, progress_kind)
        assert deadlines.idle_deadline == now + 70.0
        progress_time = now + 40.0
    else:
        assert deadlines.idle_deadline == now + 40.0
        progress_time = now + 10.0

    assert deadlines.idle_deadline > initial_idle_deadline
    assert deadlines.next_timeout(progress_time) == 30.0

    progressed_idle_deadline = deadlines.idle_deadline
    deadlines.record_useful(progress_time + 5.0, ActivityKind.KEEPALIVE)

    assert deadlines.has_progress is True
    assert deadlines.idle_deadline == progressed_idle_deadline
    assert deadlines.next_timeout(progress_time + 5.0) == 25.0
    assert deadlines.safety_deadline == now + 900.0
