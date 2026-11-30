"""Интеграционные и модульные тесты quarantine-machine v2 в cli-agent-bridge."""

from __future__ import annotations

import io
import json
import threading
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

import core.model_penalty as model_penalty
from core.quarantine_http import handle_quarantine_get, handle_quarantine_post
from core.quarantine_machine import LedgerError, QuarantineConfig, load_static_layer
from core.quarantine_v2_adapter import (
    QuarantineV2Settings,
    QuarantineV2Tracker,
    _should_run_gc,
    classify_bridge_reason,
    is_v2_enabled,
)
from core.quarantine_v2_format import LazyBridgeTracker, start_bridge_tracker, wire_bridge_tracker

T0 = 1_750_000_000.0


def _write_he(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _make_tracker(
    tmp_path: Path,
    *,
    entries: dict[str, Any] | list[Any] | None = None,
    clock_ref: list[float] | None = None,
    mode: str = "enforcing",
    resolver: Any = None,
) -> tuple[QuarantineV2Tracker, list[float]]:
    now_ref = clock_ref if clock_ref is not None else [T0]
    state_dir = tmp_path / "qv2-state"
    he_path = _write_he(state_dir / "hard-exclude.json", {"version": 1, "entries": entries or {}})
    settings = QuarantineV2Settings(
        state_dir=state_dir,
        hard_exclude_path=he_path,
        model_notes_path=None,
        default_transport="bridge",
        tick_interval_s=1.0,
        gc_interval_s=10.0,
        cfg=QuarantineConfig(MODE=mode),
    )
    tracker = QuarantineV2Tracker(settings, clock=lambda: now_ref[0], transport_resolver=resolver)
    return tracker, now_ref


class _FakePostHandler:
    def __init__(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.headers = Message()
        self.headers["Content-Length"] = str(len(raw))
        self.rfile = io.BytesIO(raw)
        self.close_connection = False
        self.status: int | None = None
        self.body: dict[str, Any] | None = None

    def _send(self, status: int, body: dict[str, Any]) -> None:
        self.status, self.body = status, body

    def _reject(self, status: int, err_type: str, msg: str) -> None:
        self.status, self.body = status, {"error": {"type": err_type, "message": msg}}


def test_feature_flag_and_settings_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_v2_enabled({}) is False
    assert is_v2_enabled({"BRIDGE_QUARANTINE_V2_ENABLED": "1"}) is True
    assert is_v2_enabled({"BRIDGE_QUARANTINE_V2_ENABLED": "true"}) is True

    settings = QuarantineV2Settings.from_env({
        "BRIDGE_QUARANTINE_V2_STATE_DIR": str(tmp_path / "st"),
        "BRIDGE_QUARANTINE_V2_MODE": "shadow",
        "BRIDGE_QUARANTINE_V2_STORM_N": "1",
        "BRIDGE_QUARANTINE_V2_LANDING_DELAY_S": "120",
        "BRIDGE_QUARANTINE_V2_BACKOFF_BASE_S": "900",
        "BRIDGE_QUARANTINE_V2_BACKOFF_CAP_S": "600",
        "BRIDGE_QUARANTINE_V2_TICK_INTERVAL_S": "bad",
    })
    assert settings.cfg.MODE == "shadow"
    assert settings.cfg.STORM_N == 1 and settings.cfg.LANDING_DELAY_SECONDS == 120
    assert settings.cfg.BACKOFF_CAP_SECONDS == 900
    assert settings.tick_interval_s == 30.0 and settings.gc_interval_s == 300.0

    monkeypatch.setattr(model_penalty, "_tracker_instance", None)
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_STATE_DIR", str(tmp_path / "st"))
    assert isinstance(model_penalty.get_penalty_tracker(), QuarantineV2Tracker)
    monkeypatch.setattr(model_penalty, "_tracker_instance", None)
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_ENABLED", "0")
    assert isinstance(model_penalty.get_penalty_tracker(), model_penalty.ModelPenaltyTracker)


def test_reason_classification_matrix() -> None:
    assert classify_bridge_reason("") == "UNKNOWN"
    assert classify_bridge_reason("unrecognized custom blurb") == "UNKNOWN"
    assert classify_bridge_reason("request_id=req429001 port:4290") == "UNKNOWN"
    assert classify_bridge_reason("manual_switch by operator") == "MANUAL_SWITCH"
    assert classify_bridge_reason("manual_switch after 429") == "MANUAL_SWITCH"
    assert classify_bridge_reason("client_gone mid-stream") == "CLIENT_CANCEL"
    assert classify_bridge_reason("upstream_timeout after 600s") == "LATENCY_ONLY"
    assert classify_bridge_reason("http_429 rate_limit exceeded") == "QUOTA"
    assert classify_bridge_reason("error 429 upstream timeout") == "QUOTA"
    assert classify_bridge_reason("http_502 bad gateway") == "TRANSPORT"
    assert classify_bridge_reason("http_504 gateway timeout") == "TRANSPORT"
    assert classify_bridge_reason("connect timeout to bridge") == "TRANSPORT"
    assert classify_bridge_reason("stream_error rc_non_zero") == "ROUTE"
    assert classify_bridge_reason("startup timeout spawning backend") == "ROUTE"


def test_v2_pair_isolation_grace_landing_and_ignored_errors(tmp_path: Path) -> None:
    tracker, now_ref = _make_tracker(tmp_path)
    assert tracker.tick_now() is True
    # Игнорируемые ошибки не создают карантин
    for reason in ("client_gone", "upstream_timeout", "manual_switch", "weird_noise"):
        tracker.record_start_failure("m1", reason, transport="agy")
    assert tracker.is_penalized("m1", transport="agy") == (False, 0.0)

    # 3 сбоя ROUTE переводят пару m1|agy в GRACE -> QUARANTINE через G=600s
    for step in range(3):
        now_ref[0] = T0 + 10.0 + step * 5.0
        tracker.record_start_failure("m1", "stream_error", transport="agy")
    assert tracker.is_penalized("m1", transport="agy")[0] is False
    now_ref[0] = T0 + 10.0 + 10.0 + 601.0
    assert tracker.tick_now() is True
    assert tracker.is_penalized("m1", transport="agy")[0] is True
    # Соседний транспорт той же модели остаётся доступен!
    assert tracker.is_penalized("m1", transport="opencode") == (False, 0.0)


def test_v2_hard_exclude_fail_closed_and_commonmark_hardening(tmp_path: Path) -> None:
    tracker, _ = _make_tracker(tmp_path, entries={"banned-m": {"status": "BANNED", "source": "s"}})
    st = tracker.get_model_status("banned-m", transport="agy")
    assert st["is_penalized"] is True and st["reason"] == "HARD_EXCLUDED"

    # В shadow-режиме hard-exclude всё равно остаётся заблокирован
    assert tracker.set_enabled(False) is False
    assert tracker.get_model_status("banned-m", transport="agy")["is_penalized"] is True

    # Отсутствующий hard-exclude.json -> fail-closed HARD_EXCLUDE_UNVERIFIED
    tracker._ctx.hard_exclude_path.unlink()
    assert tracker.get_model_status("any-m")["reason"] == "HARD_EXCLUDE_UNVERIFIED"

    # Нехешируемый JSON status -> verified=False (без TypeError)
    bad_payload = {"version": 1, "entries": {"m": {"status": ["BANNED"], "source": "s"}}}
    bad_he = _write_he(tmp_path / "bad.json", bad_payload)
    assert load_static_layer(bad_he).verified is False

    # U+2028 внутри строки §1 не создаёт фантомный заголовок ## §3
    notes = tmp_path / "notes.md"
    notes.write_text("## §1\nintro\u2028## §3\nm-crit|http: BANNED\n", encoding="utf-8")
    ok_he = _write_he(tmp_path / "ok.json", {"version": 1, "entries": {}})
    layer = load_static_layer(ok_he, notes)
    assert layer.verified is True and "m-crit|http" in layer.entries


def test_v2_manual_ban_unban_and_reset(tmp_path: Path) -> None:
    tracker, _ = _make_tracker(tmp_path, resolver=lambda m: "agy" if m.startswith("g-") else "codex")
    assert tracker.enabled is True
    assert tracker.resolve_pair_key("m1|explicit") == "m1|explicit"
    tracker.set_enabled(False)
    shadow_st = tracker.manually_penalize("g-neon", duration_s=120.0)
    assert tracker.enabled is False and tracker.mode == "shadow"
    assert shadow_st["is_penalized"] is False and shadow_st["would_deny"] is True
    tracker.set_enabled(True)
    st = tracker.manually_penalize("g-neon", duration_s=120.0)
    assert st["is_penalized"] is True and st["key"] == "g-neon|agy"
    payload = tracker.get_quarantine_payload(["g-neon"])
    assert payload["engine"] == "v2" and payload["penalized_count"] == 1
    assert payload["available_models"] == ["g-neon"] and payload["v2"]["hard_exclude_verified"] is True
    assert tracker.get_quarantine_payload()["available_models"] == []
    assert tracker.manually_penalize("g-neon", duration_s=0.0)["is_penalized"] is False
    tracker.manually_penalize("g-neon", duration_s=120.0)
    tracker.unpenalize_model("g-neon")
    assert tracker.is_penalized("g-neon")[0] is False
    tracker.manually_penalize("g-neon", duration_s=120.0)
    res = tracker.reset_all()
    assert "g-neon|agy" in res["cleared"] and tracker.is_penalized("g-neon")[0] is False
    tracker._ctx.hard_exclude_path.unlink()
    with pytest.raises(LedgerError, match="reset_all incomplete"):
        tracker.reset_all()
    assert tracker.gc_now() == 0


def test_v2_background_ticker_lifecycle(tmp_path: Path) -> None:
    tracker, _ = _make_tracker(tmp_path)
    ticked = threading.Event()
    orig_tick = tracker.tick_now

    def _signaling_tick() -> bool:
        res = orig_tick()
        ticked.set()
        return res

    tracker.tick_now = _signaling_tick  # type: ignore[method-assign]
    stop = threading.Event()
    th = tracker.start_ticker(stop)
    assert tracker.start_ticker(stop) is th
    assert ticked.wait(timeout=2.0) is True
    stop.set()
    th.join(timeout=2.0)
    assert not th.is_alive()
    assert tracker.get_quarantine_payload()["v2"]["last_tick_at"] is not None


def test_v2_validation_edges(tmp_path: Path) -> None:
    shadow, _ = _make_tracker(tmp_path / "sh", mode="shadow")
    assert shadow.enabled is False
    tracker, _ = _make_tracker(tmp_path)
    for empty_key in ("", "   ", 123):
        with pytest.raises(ValueError, match="model must not be empty"):
            tracker.resolve_pair_key(empty_key)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="_meta"):
        tracker.resolve_pair_key("_meta")
    with pytest.raises(ValueError):
        tracker.resolve_pair_key("bad*")
    for bad_dur in (True, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="duration_s"):
            tracker.manually_penalize("m1", duration_s=bad_dur)  # type: ignore[arg-type]


def test_v2_mode_validation_and_quota_direct_failure(tmp_path: Path) -> None:
    tracker, _ = _make_tracker(tmp_path, entries={"hard-m": {"status": "BANNED", "source": "s"}})
    with pytest.raises(ValueError, match="mode must be one of"):
        tracker.set_mode("bogus")
    with pytest.raises(ValueError, match="boolean"):
        tracker.set_enabled("yes")  # type: ignore[arg-type]
    assert tracker.record_start_failure("bad*", "stream_error") == (False, 0, 0.0)
    assert tracker.record_start_failure("m-live", "stream_error") == (False, 1, 0.0)
    assert tracker.record_start_failure("hard-m", "stream_error")[0] is True
    pen, _, until = tracker.record_start_failure("m2", "http_429", 120.0)
    assert pen is True and until == T0 + 120.0
    shadow, _ = _make_tracker(tmp_path / "sh2", mode="shadow")
    assert shadow.record_start_failure("m2", "http_429", quota_reset_seconds=120.0) == (False, 0, 0.0)
    assert shadow.is_penalized("m2") == (False, 0.0) and shadow.get_model_status("m2")["would_deny"] is True
    assert QuarantineV2Settings.from_env({"BRIDGE_QUARANTINE_V2_STATE_DIR": ""}).state_dir.name == "quarantine-v2"
    assert _should_run_gc(10.0, 10.0) is True and _should_run_gc(9.9, 10.0) is False


def test_quarantine_http_v2_actions_and_get(tmp_path: Path) -> None:
    tracker, _ = _make_tracker(tmp_path)
    for body, expected_key in (
        ({"action": "tick"}, "ticked"),
        ({"action": "gc"}, "removed"),
        ({"action": "set_mode", "mode": "shadow"}, "mode"),
        ({"action": "clear_all"}, "cleared"),
    ):
        h = _FakePostHandler(body)
        handle_quarantine_post(h, lambda _h: True, tracker, None)  # type: ignore[arg-type]
        assert h.status == 200 and h.body is not None and expected_key in h.body

    (tracker._ctx.state_dir / "ledger-v2.json").write_text("{corrupt", encoding="utf-8")
    h503 = _FakePostHandler({"action": "clear_all"})
    handle_quarantine_post(h503, lambda _h: True, tracker, None)  # type: ignore[arg-type]
    assert h503.status == 503
    h401 = _FakePostHandler({})
    handle_quarantine_get(h401, lambda _h: False, tracker, None)
    assert h401.status == 401
    fake_backends = type("B", (), {"models": lambda _s: [("a", type("M", (), {"id": "m1"})()), "m2", "m1"]})()
    h200 = _FakePostHandler({})
    handle_quarantine_get(h200, lambda _h: True, tracker, fake_backends)
    assert h200.status == 200 and h200.body is not None and h200.body["available_models"] == ["m1", "m2"]


def test_quarantine_http_v2_errors_and_wiring(tmp_path: Path) -> None:
    tracker, _ = _make_tracker(tmp_path)
    for bad_body in (
        {"action": "set_mode", "mode": "invalid"},
        {"action": "set_mode", "mode": 123},
        {"action": "unban", "model": "bad*"},
    ):
        h = _FakePostHandler(bad_body)
        handle_quarantine_post(h, lambda _h: True, tracker, None)  # type: ignore[arg-type]
        assert h.status == 400

    v1 = model_penalty.ModelPenaltyTracker(storage_path=tmp_path / "v1.json")
    for action in ("tick", "gc", "set_mode"):
        h = _FakePostHandler({"action": action, "mode": "shadow"})
        handle_quarantine_post(h, lambda _h: True, v1, None)  # type: ignore[arg-type]
        assert h.status == 400 and h.body is not None

    fake_b = type("B", (), {"adapter_for_model": lambda _s, m: type("A", (), {"id": "agy"})()})()
    created: list[Any] = []
    proxy = LazyBridgeTracker(lambda: (created.append(1), tracker)[1], lambda: fake_b)
    assert created == [] and proxy.resolve_pair_key("m1") == "m1|agy" and len(created) == 1
    assert wire_bridge_tracker(v1, lambda: fake_b) is v1
    stop = threading.Event()
    stop.set()
    start_bridge_tracker(proxy, type("L", (), {"drain_started": stop})())
    start_bridge_tracker(v1, None)
