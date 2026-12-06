"""Unit tests for resident_poll_slice and claude_p_sse_policy."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from core.claude_p_sse_policy import ClaudeSsePolicyConfig, SseStreamState
from core.stdio_resident.process_io import TIMEOUT
from core.stdio_resident.resident_poll_slice import (
    PollSliceOptions,
    effective_pre_header_keepalive_enabled,
    keepalive_killswitch_active,
    read_next_with_poll_slice,
    resolve_keepalive_interval_s,
    resolve_poll_slice_s,
)
from core.stdio_resident.runtime_types import ResidentStreamError


class _FakeProc:
    def __init__(self, rc: int | None = 1) -> None:
        self.rc = rc
        self.poll_calls = 0

    def poll(self) -> int | None:
        self.poll_calls += 1
        return self.rc


class _FakeHandle:
    def __init__(self, alive_seq: list[bool], proc: _FakeProc) -> None:
        self._alive_seq = list(alive_seq)
        self.proc = proc

    def is_alive(self) -> bool:
        if self._alive_seq:
            return self._alive_seq.pop(0)
        return False


def test_dead_child_fast_fail_reaps_zombie_and_skips_keepalive() -> None:
    """Dead child triggers proc.poll(), raises ResidentStreamError <= 5s, 0 keepalive ticks."""
    proc = _FakeProc(rc=137)
    handle = _FakeHandle([True, False], proc)
    ka_ticks = 0
    clock = [0.0]

    def _now() -> float:
        return clock[0]

    def _read_next(_h: object, _step: float) -> tuple[str, object]:
        clock[0] += 20.0
        return TIMEOUT, None

    def _keepalive() -> bool:
        nonlocal ka_ticks
        ka_ticks += 1
        return True

    opts = PollSliceOptions(
        keepalive=_keepalive,
        keepalive_interval_s=15.0,
        now_fn=_now,
        environ={"BRIDGE_RESIDENT_POLL_SLICE_ENABLED": "1", "BRIDGE_RESIDENT_POLL_SLICE_S": "0.1"},
    )
    started = time.monotonic()
    with pytest.raises(ResidentStreamError) as exc_info:
        read_next_with_poll_slice(_read_next, handle, 120.0, opts)
    elapsed = time.monotonic() - started

    assert elapsed <= 5.0
    assert exc_info.value.code == "resident_process_exited"
    assert proc.poll_calls == 1
    assert ka_ticks == 0


def test_poll_slice_s_clamp_and_killswitch(tmp_path: Path) -> None:
    """BRIDGE_RESIDENT_POLL_SLICE_S clamps to [0.05, 1.0]; killswitch file disables keepalive."""
    assert resolve_poll_slice_s({}) == 0.5
    assert resolve_poll_slice_s({"BRIDGE_RESIDENT_POLL_SLICE_S": "0.001"}) == 0.05
    assert resolve_poll_slice_s({"BRIDGE_RESIDENT_POLL_SLICE_S": "5.0"}) == 1.0
    assert resolve_poll_slice_s({"BRIDGE_RESIDENT_POLL_SLICE_S": "nan"}) == 0.5
    assert resolve_poll_slice_s({"BRIDGE_RESIDENT_POLL_SLICE_S": "bad"}) == 0.5

    ks_path = tmp_path / "keepalive.killswitch"
    env = {
        "BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED": "true",
        "BRIDGE_KEEPALIVE_KILLSWITCH_PATH": str(ks_path),
    }
    assert effective_pre_header_keepalive_enabled(env) is True
    ks_path.write_text("stop", encoding="utf-8")
    assert effective_pre_header_keepalive_enabled(env) is False


def test_keepalive_false_raises_client_disconnected_without_updating_ref() -> None:
    """keepalive() returning False raises ResidentStreamError(client_disconnected) and keeps last_ka_ref."""
    handle = _FakeHandle([True, True, True], _FakeProc(rc=None))
    clock = [0.0]
    last_ka_ref = [0.0]

    def _now() -> float:
        return clock[0]

    def _read_next(_h: object, _step: float) -> tuple[str, object]:
        clock[0] += 5.0
        return TIMEOUT, None

    opts = PollSliceOptions(
        keepalive=lambda: False,
        now_fn=_now,
        last_ka_ref=last_ka_ref,
        environ={"BRIDGE_KEEPALIVE_INTERVAL_S": "5.0"},
    )
    with pytest.raises(ResidentStreamError) as exc_info:
        read_next_with_poll_slice(_read_next, handle, 30.0, opts)

    assert exc_info.value.code == "client_disconnected"
    assert last_ka_ref == [0.0]


def test_killswitch_permission_error_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PermissionError from os.lstat in keepalive_killswitch_active fails closed (returns True)."""
    def _raise_permission_error(_path: str) -> os.stat_result:
        raise PermissionError("access denied")

    monkeypatch.setattr(os, "lstat", _raise_permission_error)
    assert keepalive_killswitch_active(
        {"BRIDGE_KEEPALIVE_KILLSWITCH_PATH": str(tmp_path / "blocked.ks")}
    ) is True


def test_resolve_keepalive_interval_s_clamps_and_defaults() -> None:
    """BRIDGE_KEEPALIVE_INTERVAL_S defaults to 15.0, clamps to [1.0, 300.0], handles non-finite."""
    assert resolve_keepalive_interval_s({}) == 15.0
    assert resolve_keepalive_interval_s({"BRIDGE_KEEPALIVE_INTERVAL_S": "0.1"}) == 1.0
    assert resolve_keepalive_interval_s({"BRIDGE_KEEPALIVE_INTERVAL_S": "999"}) == 300.0
    assert resolve_keepalive_interval_s({"BRIDGE_KEEPALIVE_INTERVAL_S": "42.5"}) == 42.5
    assert resolve_keepalive_interval_s({"BRIDGE_KEEPALIVE_INTERVAL_S": "nan"}) == 15.0
    assert resolve_keepalive_interval_s({"BRIDGE_KEEPALIVE_INTERVAL_S": "inf"}) == 15.0
    assert resolve_keepalive_interval_s({"BRIDGE_KEEPALIVE_INTERVAL_S": "bad"}) == 15.0


def test_claude_p_sse_policy_queue_wait_and_post_dispatch_live() -> None:
    """ClaudeSsePolicyConfig and SseStreamState enforce fail_503 and post_dispatch_live."""
    cfg_default = ClaudeSsePolicyConfig.from_env({})
    cfg_enabled = ClaudeSsePolicyConfig.from_env(
        {"BRIDGE_CLAUDE_P_PRE_HEADER_KEEPALIVE_ENABLED": "true"}
    )
    assert cfg_default.pre_header_keepalive_enabled is False
    assert cfg_default.queue_overload_action == "fail_503"
    assert cfg_enabled.pre_header_keepalive_enabled is True
    assert cfg_enabled.queue_overload_action == "fail_503"

    state = SseStreamState()
    assert state.should_emit_keepalive(cfg=cfg_enabled, child_alive=True) is False
    assert state.queue_wait_decision(cfg_enabled.pre_header_wait_s + 1.0, cfg_enabled) == "fail_503"

    state.enter_post_dispatch_live()
    assert state.phase == "post_dispatch_live"
    assert state.headers_sent is False
    assert state.should_emit_keepalive(cfg=cfg_default, child_alive=True) is False
    assert state.should_emit_keepalive(cfg=cfg_enabled, child_alive=False) is False
    assert state.should_emit_keepalive(cfg=None, child_alive=True) is False
    assert state.should_emit_keepalive(cfg=cfg_enabled, child_alive=True) is True

    state.mark_headers_sent()
    assert state.should_emit_keepalive(cfg=cfg_default, child_alive=False) is True
