"""Tests for core.muse_budget_breaker and MuseUsageClient integration (W2A)."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from core.muse_budget_breaker import (
    InflightQuotaGuard,
    MuseBudgetConfig,
    evaluate_snapshot,
    is_snapshot_fresh,
    load_muse_budget_config,
)
from core.muse_usage_client import MuseUsageClient, MuseUsageSnapshot


def _snap(
    *,
    status: str = "ok",
    win: float = 20.0,
    week: float = 10.0,
    as_of_ms: int = 1_700_000_000_000,
    reset_at: int | None = 1_700_010_000,
    err: str | None = None,
) -> MuseUsageSnapshot:
    return MuseUsageSnapshot(
        status=status,
        tier="Muse Code Max Usage",
        window_used_percent=win,
        weekly_used_percent=week,
        reset_at=reset_at,
        as_of_ms=as_of_ms,
        source="mint",
        error_code=err,
    )


def test_config_precedence_dynamic_config_and_env(tmp_path: Path) -> None:
    cfg_file = tmp_path / "dynamic_config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "MUSE_USAGE_ROUTER_ENABLED": True,
                "muse_usage": {
                    "window_pct": 92,
                    "weekly_pct": 88,
                    "max_stale_age_s": 90,
                    "inflight_max": 3,
                    "unknown_policy": "fail-closed",
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_muse_budget_config({"BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg_file)})
    assert cfg.router_enabled is True
    assert cfg.window_pct == 92.0
    assert cfg.weekly_pct == 88.0
    assert cfg.max_stale_age_s == 90.0
    assert cfg.inflight_max == 3
    assert cfg.unknown_policy == "fail-closed"

    # dynamic_config wins over env; empty env does not override config; env supplies unset keys
    cfg2 = load_muse_budget_config(
        {
            "BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg_file),
            "MUSE_USAGE_ROUTER_ENABLED": "0",
            "MUSE_USAGE_WINDOW_PCT": "80",
            "MUSE_USAGE_UNKNOWN_POLICY": "",
        }
    )
    assert cfg2.router_enabled is True
    assert cfg2.window_pct == 92.0
    assert cfg2.unknown_policy == "fail-closed"

    # env overrides safe default when key omitted from dynamic_config, and string "false" parses cleanly
    cfg_partial = tmp_path / "dynamic_partial.json"
    cfg_partial.write_text(json.dumps({"MUSE_USAGE_ROUTER_ENABLED": "false", "muse_usage": {}}), encoding="utf-8")
    cfg3 = load_muse_budget_config(
        {"BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg_partial), "MUSE_USAGE_WINDOW_PCT": "85", "MUSE_USAGE_UNKNOWN_POLICY": "fail-closed"}
    )
    assert cfg3.router_enabled is False
    assert cfg3.window_pct == 85.0
    assert cfg3.unknown_policy == "fail-closed"


def test_soft_threshold_and_unknown_policies() -> None:
    cfg = MuseBudgetConfig(router_enabled=True, window_pct=95.0, weekly_pct=90.0, unknown_policy="fail-open")
    assert evaluate_snapshot(_snap(win=94.9, week=89.9), cfg).status == "ok"
    tripped_win = evaluate_snapshot(_snap(win=95.0, week=10.0), cfg)
    assert tripped_win.status == "exhausted" and tripped_win.error_code == "soft_threshold_exceeded"
    tripped_week = evaluate_snapshot(_snap(win=10.0, week=90.0), cfg)
    assert tripped_week.status == "exhausted"

    unk = _snap(status="unknown", err="probe_err")
    assert evaluate_snapshot(unk, cfg).status == "unknown"
    closed_cfg = MuseBudgetConfig(router_enabled=True, unknown_policy="fail-closed")
    assert evaluate_snapshot(unk, closed_cfg).status == "exhausted"


def test_as_of_ms_and_monotonic_staleness() -> None:
    now_ms = 1_700_000_200_000.0
    fresh_snap = _snap(as_of_ms=int(now_ms - 30_000))
    stale_asof = _snap(as_of_ms=int(now_ms - 180_000))
    assert is_snapshot_fresh(fresh_snap, fetched_mono=100.0, now_mono=110.0, now_epoch_ms=now_ms, max_stale_age_s=120.0)
    assert not is_snapshot_fresh(stale_asof, fetched_mono=100.0, now_mono=110.0, now_epoch_ms=now_ms, max_stale_age_s=120.0)
    assert not is_snapshot_fresh(fresh_snap, fetched_mono=100.0, now_mono=230.0, now_epoch_ms=now_ms, max_stale_age_s=120.0)


def test_inflight_guard_caps_and_releases_on_error() -> None:
    guard = InflightQuotaGuard()
    with guard.reserve(2) as g1, guard.reserve(2) as g2, guard.reserve(2) as g3:
        assert g1 is True and g2 is True and g3 is False
        assert guard.active_count() == 2
    assert guard.active_count() == 0
    with pytest.raises(RuntimeError):
        with guard.reserve(1) as g_ok:
            assert g_ok is True
            raise RuntimeError("boom")
    assert guard.active_count() == 0


def test_client_stale_age_and_soft_threshold_when_router_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_ms = int(time.time() * 1000)
    payload_ok = json.dumps(
        {
            "schemaVersion": 1,
            "allowance": {
                "tier": "Muse Code Max Usage",
                "window": {"usedPercent": 96, "resetsAtMs": now_ms + 3600_000},
                "weekly": {"usedPercent": 20, "resetsAtMs": now_ms + 86400_000},
                "asOfMs": now_ms,
                "source": "mint",
            },
            "reason": None,
            "hint": None,
        }
    )
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text(
        json.dumps({"MUSE_USAGE_ROUTER_ENABLED": True, "muse_usage": {"window_pct": 95, "max_stale_age_s": 60}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    client = MuseUsageClient(runner=lambda _argv: (0, payload_ok, ""))
    snap = client.get_snapshot()
    assert snap.status == "exhausted" and snap.error_code == "soft_threshold_exceeded"

    # Wait timeout stale check rejects expired cached snapshot
    stale_payload = json.dumps(
        {
            "schemaVersion": 1,
            "allowance": {
                "tier": "Muse Code Max Usage",
                "window": {"usedPercent": 10, "resetsAtMs": now_ms + 3600_000},
                "weekly": {"usedPercent": 10, "resetsAtMs": now_ms + 86400_000},
                "asOfMs": now_ms - 600_000,
                "source": "mint",
            },
            "reason": None,
            "hint": None,
        }
    )
    clk = [100.0]
    gate = threading.Event()
    calls = [0]

    def slow_runner(_argv: list[str]) -> tuple[int, str, str]:
        calls[0] += 1
        if calls[0] == 1:
            return (0, stale_payload, "")
        gate.wait(timeout=2.0)
        return (0, payload_ok, "")

    c2 = MuseUsageClient(runner=slow_runner, ttl_s=1.0, clock=lambda: clk[0])
    _ = c2.get_snapshot()
    clk[0] = 200.0
    res = c2.get_snapshot(wait_timeout_s=0.05)
    gate.set()
    assert res.status == "unknown" and res.error_code == "stale_expired"

    # Freshness TTL respects min(ttl_s, max_stale_age_s) -> triggers automatic refresh at max_stale_age_s
    cfg.write_text(
        json.dumps({"MUSE_USAGE_ROUTER_ENABLED": True, "muse_usage": {"window_pct": 95, "max_stale_age_s": 5}}),
        encoding="utf-8",
    )
    ok_fresh = json.dumps(
        {
            "schemaVersion": 1,
            "allowance": {
                "tier": "Muse Code Max Usage",
                "window": {"usedPercent": 10, "resetsAtMs": now_ms + 3600_000},
                "weekly": {"usedPercent": 10, "resetsAtMs": now_ms + 86400_000},
                "asOfMs": int(time.time() * 1000),
                "source": "mint",
            },
        }
    )
    clk3 = [10.0]
    c3_calls = [0]

    def count_runner(_argv: list[str]) -> tuple[int, str, str]:
        c3_calls[0] += 1
        return (0, stale_payload if c3_calls[0] == 1 else ok_fresh, "")

    c3 = MuseUsageClient(runner=count_runner, ttl_s=60.0, clock=lambda: clk3[0])
    # First fetch has stale asOfMs -> immediately rejected as stale_expired
    assert c3.get_snapshot().error_code == "stale_expired"
    # Advancing past max_stale_age_s (5s < ttl 60s) forces refresh automatically
    clk3[0] = 20.0
    assert c3.get_snapshot().status == "ok" and c3_calls[0] == 2

    # Stale exhausted snapshot NEVER downgrades to allowed under default fail-open
    from core.muse_budget_breaker import apply_budget_policy

    exh_stale = _snap(status="exhausted", win=100.0, as_of_ms=now_ms - 600_000)
    assert apply_budget_policy(exh_stale, fetched_mono=10.0, now_mono=100.0).status == "exhausted"


def test_http_dispatch_inflight_scope_caps_concurrent_muse_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from core import http_post_dispatch as hpd
    from core.muse_budget_breaker import apply_budget_policy, shared_inflight_guard

    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text(
        json.dumps({"MUSE_USAGE_ROUTER_ENABLED": True, "muse_usage": {"inflight_max": 1}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    assert shared_inflight_guard().active_count() == 0

    entered = threading.Event()
    release = threading.Event()
    reentrant_status: list[str] = []
    sent_2: list[tuple[int, object]] = []
    monkeypatch.setattr(hpd, "_attach_native", lambda _r, _c, _a: True)

    def blocking_serve(_route: object, _ctx: object, _snapshot: object = None) -> None:
        reentrant_status.append(apply_budget_policy(_snap()).status)
        entered.set()
        release.wait(timeout=3.0)

    monkeypatch.setattr(hpd, "_serve_native", blocking_serve)
    r1 = SimpleNamespace(model={"backend": "muse"}, handler=SimpleNamespace(_send=lambda *_a: None))
    r2 = SimpleNamespace(model={"backend": "muse"}, handler=SimpleNamespace(_send=lambda s, b: sent_2.append((s, b))))
    t1 = threading.Thread(target=hpd._run_native_scoped, args=(r1, {}, object()))
    t1.start()
    assert entered.wait(timeout=2.0)
    assert shared_inflight_guard().active_count() == 1
    assert reentrant_status == ["ok"]  # active thread does not self-block when cap=1
    hpd._run_native_scoped(r2, {}, object())
    release.set()
    t1.join(timeout=2.0)
    assert shared_inflight_guard().active_count() == 0
    assert sent_2 and sent_2[0][0] == 503
    assert sent_2[0][1]["error"]["error_code"] == "inflight_cap_reached"
