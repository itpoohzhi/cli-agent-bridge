"""Unit tests for non-blocking MuseUsageClient hot-path and warm_up_muse_usage."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from core.muse_usage_client import MuseUsageClient, hot_wait_timeout_s
from core.muse_usage_failover import _MUSE_USAGE_GATE, warm_up_muse_usage

OK_JSON = (
    '{"schemaVersion":1,"allowance":{"tier":"t","window":{"usedPercent":5,"resetsAtMs":1795446181000},'
    '"weekly":{"usedPercent":5,"resetsAtMs":1795996800000},"asOfMs":1795436896748,"source":"mint"}}'
)


def test_gate_hot_wait_nonblocking_and_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MUSE_USAGE_BG_REFRESH_ENABLED", raising=False)
    monkeypatch.delenv("MUSE_USAGE_HOT_WAIT_TIMEOUT_S", raising=False)
    gate, calls = threading.Event(), []

    def slow(_argv: list[str]) -> tuple[int, str, str]:
        calls.append(1)
        gate.wait(timeout=2.0)
        return 0, OK_JSON, ""

    host = SimpleNamespace(_MUSE_USAGE_CLIENT=MuseUsageClient(runner=slow, ttl_s=30.0))
    t0 = time.monotonic()
    snap = _MUSE_USAGE_GATE.snapshot(host)
    assert time.monotonic() - t0 < 0.05 and snap.status == "unknown" and snap.error_code == "refresh_pending"
    gate.set()

    warm_done = threading.Event()
    warm_host = SimpleNamespace(
        _MUSE_USAGE_CLIENT=MuseUsageClient(runner=lambda _a: (warm_done.set() or 0, OK_JSON, ""), ttl_s=30.0)
    )
    warm_up_muse_usage(warm_host)
    assert warm_done.wait(timeout=2.0)

    monkeypatch.setenv("MUSE_USAGE_BG_REFRESH_ENABLED", "0")
    assert hot_wait_timeout_s() == 0.25
    skipped: list[int] = []
    warm_up_muse_usage(SimpleNamespace(_MUSE_USAGE_CLIENT=MuseUsageClient(runner=lambda _a: (skipped.append(1) or 0, OK_JSON, ""))))
    assert skipped == []

    def short_runner(_argv: list[str]) -> tuple[int, str, str]:
        time.sleep(0.05)
        return 0, OK_JSON, ""

    snap_sync = _MUSE_USAGE_GATE.snapshot(
        SimpleNamespace(_MUSE_USAGE_CLIENT=MuseUsageClient(runner=short_runner, ttl_s=30.0))
    )
    assert snap_sync.status == "ok"
