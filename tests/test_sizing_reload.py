# pyright: strict
"""Проверки конкурентной перезагрузки, fail-closed и restartless kill-switch."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from core.model_sizing import AttemptSizing, Mode, RouteKey
from core.sizing_snapshot import SizingSnapshotStore, build_legacy_decision

MODE = "BRIDGE_MODEL_SIZING_MODE"
CEILING_OUT = "BRIDGE_SIZING_CEILING_OUT_BYTES"
OPENKODO: RouteKey = ("openkodo", "deepseek-v4.1-flash")
OPENCODE_GO: RouteKey = ("opencode-go", "deepseek-v4.1-flash")


def _fleet() -> dict[str, list[dict[str, object]]]:
    return {
        "models": [
            {"backend": "openkodo", "id": "deepseek-v4.1-flash", "context_window": 1_000_000, "max_tokens": 65_536, "output_budget_injection": True},
            {"backend": "opencode-go", "id": "deepseek-v4.1-flash", "context_window": 1_000_000, "max_tokens": 384_000, "output_budget_injection": True},
        ]
    }


def _digest(a: AttemptSizing) -> tuple[object, ...]:
    return (a.generation, a.mode, a.applied.tokens, a.applied.bytes, a.applied.injection, a.applied.slot_rss_bytes, a.shadow)


def test_concurrent_reload_preserves_pinned_attempts_and_exposes_off_immediately() -> None:
    store = SizingSnapshotStore()
    fleet, legacy = _fleet(), build_legacy_decision()
    g1 = store.reload_from_fleet(fleet, {}, {MODE: "enforce"})
    expected_cand = g1.routes[OPENCODE_GO].candidate
    assert expected_cand is not None

    in_flight_count = 6
    pinned_ready = threading.Barrier(in_flight_count + 1)
    release_in_flight, off_published, off_verified, stop_readers = (
        threading.Event(), threading.Event(), threading.Event(), threading.Event()
    )
    errors: list[BaseException] = []
    err_lock = threading.Lock()
    first_off_seen: list[AttemptSizing] = []

    def record(exc: BaseException) -> None:
        with err_lock:
            errors.append(exc)

    def in_flight_worker() -> None:
        try:
            pinned = store.resolve(OPENCODE_GO)
            assert pinned.generation == g1.generation and pinned.mode == "enforce"
            before = _digest(pinned)
            pinned_ready.wait(timeout=5.0)
            assert release_in_flight.wait(timeout=5.0)
            assert _digest(pinned) == before and pinned.applied is expected_cand
        except BaseException as exc:
            record(exc)

    def continuous_reader() -> None:
        try:
            last_gen = 0
            while not stop_readers.is_set():
                att = store.resolve(OPENCODE_GO)
                assert att.generation >= last_gen
                last_gen = att.generation
                if att.mode == "off":
                    assert att.applied == legacy and att.shadow is None
                elif att.mode == "shadow":
                    assert att.applied == legacy and att.shadow == expected_cand
                else:
                    assert att.applied == expected_cand and att.shadow is None
        except BaseException as exc:
            record(exc)

    def first_new_attempt_on_off() -> None:
        try:
            assert off_published.wait(timeout=5.0)
            att = store.resolve(OPENCODE_GO)
            assert att.mode == "off" and att.applied == legacy and att.shadow is None
            first_off_seen.append(att)
            off_verified.set()
        except BaseException as exc:
            record(exc)

    threads = [
        *(threading.Thread(target=in_flight_worker) for _ in range(in_flight_count)),
        *(threading.Thread(target=continuous_reader) for _ in range(4)),
        threading.Thread(target=first_new_attempt_on_off),
    ]
    for t in threads:
        t.start()

    pinned_ready.wait(timeout=5.0)
    assert store.reload_from_fleet(fleet, {}, {MODE: "shadow"}).mode == "shadow"
    s_off = store.reload_from_fleet(fleet, {}, {MODE: "off"})
    assert s_off.mode == "off"
    off_published.set()
    assert off_verified.wait(timeout=5.0)
    assert store.reload_from_fleet(fleet, {}, {MODE: "enforce"}).mode == "enforce"

    release_in_flight.set()
    stop_readers.set()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert not errors
    assert len(first_off_seen) == 1 and first_off_seen[0].generation == s_off.generation
    with pytest.raises(FrozenInstanceError):
        setattr(first_off_seen[0], "mode", "enforce")


def test_invalid_reload_preserves_previous_valid_snapshot() -> None:
    store = SizingSnapshotStore()
    fleet = _fleet()
    prev = store.reload_from_fleet(fleet, {}, {MODE: "enforce"})

    dup_fleet = _fleet()
    dup_fleet["models"].append({**dup_fleet["models"][0], "backend": " OPENKODO ", "id": "DEEPSEEK-V4.1-FLASH"})
    with pytest.raises(ValueError, match="duplicate_canonical_key"):
        store.reload_from_fleet(dup_fleet, {}, {MODE: "enforce"})
    assert store.current() is prev and store.resolve(OPENCODE_GO).generation == prev.generation

    with pytest.raises(ValueError, match="ceiling_below_need"):
        store.reload_from_fleet(fleet, {}, {MODE: "enforce", CEILING_OUT: 1})
    assert store.current() is prev and store.resolve(OPENCODE_GO).applied.tokens.max_output_tokens == 384_000


def test_publish_mode_off_succeeds_despite_invalid_dynamic_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "dynamic_config.json"
    cfg_path.write_text(
        json.dumps({MODE: "enforce", CEILING_OUT: 1, "BRIDGE_SIZING_OUT_MILLI_BPT": -10}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv(MODE, "enforce")

    store, fleet = SizingSnapshotStore(), _fleet()
    prev = store.reload_from_fleet(fleet, {}, {MODE: "enforce"})
    with pytest.raises(ValueError, match="invalid BRIDGE_SIZING_OUT_MILLI_BPT"):
        store.reload_from_fleet(fleet)
    assert store.current() is prev

    off_snap = store.publish_mode_off()
    assert off_snap.mode == "off" and off_snap.generation == prev.generation + 1
    fresh = store.resolve(OPENCODE_GO)
    assert fresh.mode == "off" and fresh.applied == build_legacy_decision() and fresh.shadow is None


def test_dynamic_config_switches_mode_restartlessly_without_mutating_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv(MODE, "off")
    env_before = dict(os.environ)

    store, fleet, legacy = SizingSnapshotStore(), _fleet(), build_legacy_decision()
    transitions: tuple[Mode, ...] = ("enforce", "shadow", "off", "enforce")
    for mode in transitions:
        cfg_path.write_text(json.dumps({MODE: mode}), encoding="utf-8")
        snap = store.reload_from_fleet(fleet)
        att = store.resolve(OPENCODE_GO)
        assert snap.mode == mode and att.mode == mode
        if mode == "enforce":
            assert att.applied.tokens.max_output_tokens == 384_000 and att.shadow is None
        elif mode == "shadow":
            assert att.applied == legacy and att.shadow is not None
        else:
            assert att.applied == legacy and att.shadow is None
        assert os.environ[MODE] == "off" and dict(os.environ) == env_before
