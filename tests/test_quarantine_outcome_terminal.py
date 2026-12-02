"""W0 red-repro: контракт единого терминального исхода запроса core.quarantine_outcome (AD-001, AD-002)."""

from __future__ import annotations

import dataclasses
import importlib
import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from core.passthrough_turn_store import begin_attempt, flush_terminal
from core.quarantine_machine import Event, Ledger, QuarantineConfig, acquire_probe, record_event
from core.quarantine_machine.models import make_default_record
from core.quarantine_v2_adapter import QuarantineV2Settings, QuarantineV2Tracker, create_penalty_tracker

pytestmark = pytest.mark.red_repro
MODULE = "core.quarantine_outcome"
T0 = 1_750_000_000.0
KEY = "m|bridge"
ENV = "BRIDGE_QUARANTINE_V2_"
CFG = QuarantineConfig()

def _outcome_module() -> ModuleType:
    try:
        return importlib.import_module(MODULE)
    except ImportError as exc:
        pytest.fail(f"{MODULE} отсутствует (AD-001): {exc}")

def _sink(status: int, *, client_gone: bool = False, error_type: str = "") -> Any:
    return SimpleNamespace(status=status, _client_gone_flag=client_gone, error_type=lambda: error_type)

def _outcome(mod: ModuleType, request_id: str = "req-1", transport: str = "gw-1") -> Any:
    return mod.QuarantineOutcome("m", request_id, transport, 503, "http_503", None)

def test_outcome_is_frozen_with_contract_fields() -> None:
    mod = _outcome_module()
    names = [f.name for f in dataclasses.fields(mod.QuarantineOutcome)]
    assert names == ["model_id", "request_id", "transport", "status", "error_reason", "quota_reset_seconds"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        _outcome(mod).status = 200

def test_terminal_outcome_carries_actual_transport_and_request_id() -> None:
    mod = _outcome_module()
    out = mod.terminal_outcome(_sink(503), model_id="m", request_id="req-7", transport="gw-3")
    assert (out.model_id, out.request_id, out.transport, out.status) == ("m", "req-7", "gw-3", 503)

def test_terminal_outcome_of_client_gone_is_not_a_failure() -> None:
    mod = _outcome_module()
    assert mod.terminal_outcome(_sink(503, client_gone=True), model_id="m", request_id="r", transport="t") is None

def test_registry_records_each_request_once() -> None:
    mod = _outcome_module()
    registry = mod.TerminalOutcomeRegistry()
    for _ in range(3):
        registry.record_once(_outcome(mod))
    assert len(registry.snapshot()) == 1

def test_registry_snapshot_is_a_read_only_copy() -> None:
    mod = _outcome_module()
    registry = mod.TerminalOutcomeRegistry()
    registry.record_once(_outcome(mod))
    snap = registry.snapshot()
    with pytest.raises((TypeError, AttributeError)):
        snap["injected"] = _outcome(mod, "injected")  # type: ignore[index]
    assert "injected" not in registry.snapshot()

def test_registry_release_probe_is_idempotent_and_keeps_other_requests() -> None:
    mod = _outcome_module()
    registry = mod.TerminalOutcomeRegistry()
    registry.record_once(_outcome(mod, "req-1"))
    registry.record_once(_outcome(mod, "req-2"))
    registry.release_probe("req-1")
    registry.release_probe("req-1")
    assert "req-2" in registry.snapshot()

def test_registry_evicts_oldest_beyond_cap_and_rejects_invalid_cap() -> None:
    mod = _outcome_module()
    registry = mod.TerminalOutcomeRegistry(2)
    for i in range(3):
        assert registry.record_once(_outcome(mod, f"r{i}")) is True
    assert list(registry.snapshot()) == ["r1", "r2"]
    for bad in (0, -1, True, "3"):
        with pytest.raises(ValueError):
            mod.TerminalOutcomeRegistry(bad)

def test_terminal_outcome_success_has_no_error_and_keeps_sink_retry_after() -> None:
    mod = _outcome_module()
    ok = mod.terminal_outcome(_sink(200), model_id="m", request_id="r", transport="t")
    assert ok.error_reason == "" and ok.quota_reset_seconds is None
    sink = _sink(429)
    sink.response_headers = (("Retry-After", "90"),)
    out = mod.terminal_outcome(sink, model_id="m", request_id="r", transport="t")
    assert out.error_reason == "http_429" and out.quota_reset_seconds == 90.0

def test_parse_retry_after_clamps_and_rejects_garbage() -> None:
    parse = _outcome_module().parse_retry_after_seconds
    low, high = CFG.QUOTA_RESET_MIN_SECONDS, CFG.QUOTA_RESET_MAX_SECONDS
    assert parse((("Retry-After", str(low + 1)),), CFG) == float(low + 1)
    assert parse({"retry-after": "0"}, CFG) == float(low)
    assert parse({"Retry-After": str(high * 10)}, CFG) == float(high)
    for bad in ("nan", "inf", "-5", "abc", "", None):
        assert parse({"Retry-After": bad}, CFG) is None
    assert parse({}, CFG) is None

def _tracker(tmp_path: Path, clock: list[float], env: dict[str, str] | None = None) -> QuarantineV2Tracker:
    state = tmp_path / "qv2"
    state.mkdir(parents=True, exist_ok=True)
    (state / "he.json").write_text('{"version": 1, "entries": {}}', encoding="utf-8")
    environ = {ENV + "STATE_DIR": str(state), ENV + "HARD_EXCLUDE_PATH": str(state / "he.json"), **(env or {})}
    return QuarantineV2Tracker(QuarantineV2Settings.from_env(environ), clock=lambda: clock[0])

def _seed(tracker: QuarantineV2Tracker, **fields: Any) -> None:
    rec: Any = make_default_record(KEY)
    rec.update(fields)
    Ledger(tracker.storage_path.parent).transact(lambda d: (True, d["records"].__setitem__(KEY, rec)))

def _records(tracker: QuarantineV2Tracker) -> dict[str, Any]:
    return tracker.get_quarantine_payload()["v2"]["records"]

def _raw(tracker: QuarantineV2Tracker) -> Any:
    return Ledger(tracker.storage_path.parent).read_snapshot()["records"][KEY]

def _journal(tracker: QuarantineV2Tracker) -> list[str]:
    lines = (tracker.storage_path.parent / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line)["reason"] for line in lines if line.strip()]

def _probe_tracker(tmp_path: Path, clock: list[float], env: dict[str, str] | None = None, **seed: Any) -> QuarantineV2Tracker:
    tracker = _tracker(tmp_path, clock, env)
    _seed(tracker, state="PROBE", amnesty_at=clock[0], **seed)
    assert tracker.try_acquire_probe("m", request_id="r1") is True
    return tracker

def _race(workers: int, target: Callable[[int], bool]) -> list[bool]:
    results: list[bool] = []
    barrier = threading.Barrier(workers)

    def run(i: int) -> None:
        barrier.wait()
        results.append(target(i))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results

def test_concurrent_probe_acquire_grants_single_lease(tmp_path: Path) -> None:
    tracker = _tracker(tmp_path, [T0])
    _seed(tracker, state="PROBE", amnesty_at=T0)
    results = _race(8, lambda i: tracker.try_acquire_probe("m", request_id=f"r{i}"))
    assert results.count(True) == 1 and _raw(tracker)["probe_count"] == 1
    assert str(_raw(tracker)["probe_request_id"]).startswith("r")

def test_concurrent_terminal_outcome_of_same_request_counts_once(tmp_path: Path) -> None:
    mod, tracker = _outcome_module(), _tracker(tmp_path, [T0])
    outcome = mod.QuarantineOutcome("m", "req-1", "bridge", 503, "http_503", None)
    assert _race(8, lambda _i: tracker.record_terminal_outcome(outcome)).count(True) == 1
    assert sum(r["fails"] for r in _records(tracker).values()) == 1

def test_poison_ledger_degrades_to_read_error_without_raising(tmp_path: Path) -> None:
    tracker = _tracker(tmp_path, [T0])
    tracker.storage_path.write_text("{poison", encoding="utf-8")
    assert tracker.get_quarantine_payload()["v2"]["read_error"]
    assert isinstance(tracker.get_model_status("m"), dict)
    assert tracker.try_acquire_probe("m") is False
    tracker.record_start_failure("m", "http_503")
    assert tracker.tick_now() is False

def test_hung_probe_tick_escalates_timeout(tmp_path: Path) -> None:
    clock, cfg = [T0], CFG
    tracker = _probe_tracker(tmp_path, clock)
    clock[0] += cfg.PROBE_WINDOW_SECONDS
    assert tracker.tick_now()
    st = _records(tracker)[KEY]
    assert st["state"] == "QUARANTINE" and st["escalation_level"] == 1, st
    assert "PROBE_TIMEOUT_ESCALATED" in _journal(tracker)

def test_active_probe_with_heartbeats_over_853s_is_accepted(tmp_path: Path) -> None:
    clock, base = [T0], CFG
    env = {ENV + "PROBE_WINDOW_S": str(base.PROBE_LOCK_SECONDS * 2)}
    tracker, idle = _probe_tracker(tmp_path, clock, env), float(base.PROBE_LOCK_SECONDS * 3)
    while clock[0] - T0 < 853:
        clock[0] += base.PROBE_LOCK_SECONDS // 3
        assert tracker.heartbeat_probe("m", None, "r1", idle) is True
        assert tracker.tick_now() and _records(tracker)[KEY]["state"] == "PROBE"
    tracker.record_start_success("m", request_id="r1")
    journal = _journal(tracker)
    assert "PROBE_OK_INTERMEDIATE" in journal and "TRAFFIC_IGNORED_IN_PROBE" not in journal, journal
    assert "PROBE_TIMEOUT_ESCALATED" not in journal

def test_client_gone_releases_lease_only_for_matching_request(tmp_path: Path) -> None:
    tracker = _probe_tracker(tmp_path, [T0])
    assert tracker.release_probe("m", None, "other", "client_gone") is False
    assert _raw(tracker)["probe_request_id"] == "r1" and _raw(tracker)["probe_locked_until"] is not None
    assert tracker.release_probe("m", None, "r1", "client_gone") is True
    assert _raw(tracker)["probe_request_id"] is None and _raw(tracker)["probe_locked_until"] is None
    assert tracker.try_acquire_probe("m", request_id="r2") is True

def test_real_failure_during_probe_escalates_instead_of_idle_failopen(tmp_path: Path) -> None:
    clock, cfg = [T0], CFG
    tracker = _probe_tracker(tmp_path, clock, escalation_level=1)
    tracker.record_start_failure("m", "http_503", request_id="r1")
    st = _records(tracker)[KEY]
    assert st["state"] == "QUARANTINE" and st["escalation_level"] == 2, st
    clock[0] += cfg.PROBE_WINDOW_SECONDS
    assert tracker.tick_now()
    journal = _journal(tracker)
    assert "PROBE_FAIL_QUARANTINE" in journal and "PROBE_IDLE_TO_LIVE" not in journal, journal

_NUMERIC_ENV = tuple(
    (spec.split(":")[0], spec.split(":")[-1]) for spec in (
        "STORM_N STORM_WINDOW_SECONDS:STORM_WINDOW_S SPARSE_M SPARSE_WINDOW_SECONDS:SPARSE_WINDOW_S "
        "LANDING_DELAY_SECONDS:LANDING_DELAY_S BACKOFF_BASE_SECONDS:BACKOFF_BASE_S BACKOFF_CAP_SECONDS:BACKOFF_CAP_S "
        "PROBE_LOCK_SECONDS:PROBE_LOCK_S PROBE_RETRY_AFTER_FLOOR_SECONDS:PROBE_RETRY_AFTER_FLOOR_S "
        "MAX_PROBE_ATTEMPTS MAX_PROBE_EXTENSIONS PROBE_WINDOW_SECONDS:PROBE_WINDOW_S HEALTHY_STREAK_REQUIRED "
        "QUOTA_RESET_MIN_SECONDS:QUOTA_RESET_MIN_S QUOTA_RESET_MAX_SECONDS:QUOTA_RESET_MAX_S "
        "GC_THRESHOLD_SECONDS:GC_THRESHOLD_S LEGACY_TTL_SECONDS:LEGACY_TTL_S TICK_STALE_SECONDS:TICK_STALE_S"
    ).split()
)
_SHIFT = 7

def test_all_eighteen_numeric_config_fields_come_from_env() -> None:
    assert len(_NUMERIC_ENV) == 18
    env = {ENV + suffix: str(getattr(CFG, field) + _SHIFT) for field, suffix in _NUMERIC_ENV}
    env |= {ENV + "PROBE_IDLE_FAIL_OPEN": "0", ENV + "MODE": "shadow"}
    settings = QuarantineV2Settings.from_env(env)
    for field, _suffix in _NUMERIC_ENV:
        assert getattr(settings.cfg, field) == getattr(CFG, field) + _SHIFT, field
        assert settings.config_sources[field] == "env", field
    assert settings.cfg.PROBE_IDLE_FAIL_OPEN is False and settings.cfg.MODE == "shadow"
    assert settings.cfg.ESCALATION_MAX == CFG.ESCALATION_MAX
    assert settings.mode_source == "env"

def test_invalid_numeric_env_falls_back_to_default_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    env = {ENV + "STORM_N": "abc", ENV + "PROBE_LOCK_S": "-5", ENV + "MAX_PROBE_ATTEMPTS": "0"}
    with caplog.at_level(logging.WARNING):
        cfg = QuarantineV2Settings.from_env(env).cfg
    assert (cfg.STORM_N, cfg.PROBE_LOCK_SECONDS, cfg.MAX_PROBE_ATTEMPTS) == (CFG.STORM_N, CFG.PROBE_LOCK_SECONDS, CFG.MAX_PROBE_ATTEMPTS)
    assert sum("Invalid" in r.getMessage() for r in caplog.records) == 3

def test_mode_source_distinguishes_default_env_and_dynamic_set_mode(tmp_path: Path) -> None:
    default = _tracker(tmp_path / "d", [T0]).get_quarantine_payload()["v2"]
    assert (default["mode_source"], default["mode_persisted"]) == ("default", True)
    tracker = _tracker(tmp_path / "e", [T0], {ENV + "MODE": "shadow"})
    payload = tracker.get_quarantine_payload()
    assert payload["mode"] == "shadow" and payload["v2"]["mode_source"] == "env"
    tracker.set_mode("enforcing")
    v2 = tracker.get_quarantine_payload()["v2"]
    assert (v2["mode_source"], v2["mode_persisted"]) == ("dynamic_config", False)
    assert tracker.get_model_status("m")["mode_source"] == "dynamic_config"
    bogus = _tracker(tmp_path / "b", [T0], {ENV + "MODE": "bogus"})
    assert bogus.mode == "enforcing" and bogus.get_quarantine_payload()["v2"]["mode_source"] == "default"

def test_v2_disabled_flag_rolls_back_to_v1_without_side_effects(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state, v1 = tmp_path / "never", object()
    monkeypatch.setenv(ENV + "STATE_DIR", str(state))
    monkeypatch.setenv(ENV + "ENABLED", "0")
    assert create_penalty_tracker(lambda: v1) is v1 and not state.exists()
    monkeypatch.setenv(ENV + "ENABLED", "1")
    assert isinstance(create_penalty_tracker(lambda: v1), QuarantineV2Tracker)

def test_legacy_acquire_drops_stale_owner_lease(tmp_path: Path) -> None:
    tracker = _probe_tracker(tmp_path, [T0])
    ctx, lock = tracker._ctx, CFG.PROBE_LOCK_SECONDS  # pyright: ignore[reportPrivateUsage]
    assert acquire_probe(ctx, KEY, T0 + lock + 1).granted
    assert _raw(tracker)["probe_request_id"] is None
    record_event(ctx, Event(KEY, "OK_200", source="probe"), T0 + 2 * lock + 2, "r1")
    assert _raw(tracker)["healthy_streak"] == 0 and _journal(tracker)[-1] == "PROBE_LATE_RESULT_IGNORED"

def test_traffic_event_of_lease_owner_does_not_mutate_probe(tmp_path: Path) -> None:
    tracker = _probe_tracker(tmp_path, [T0])
    record_event(tracker._ctx, Event(KEY, "OK_200", source="traffic"), T0 + 1, "r1")  # pyright: ignore[reportPrivateUsage]
    assert _raw(tracker)["state"] == "PROBE" and _raw(tracker)["healthy_streak"] == 0
    assert _journal(tracker)[-1] == "TRAFFIC_IGNORED_IN_PROBE"

def test_explicit_release_does_not_escalate_on_next_tick(tmp_path: Path) -> None:
    clock = [T0]
    tracker = _probe_tracker(tmp_path, clock)
    assert tracker.release_probe("m", None, "r1", "client_gone") is True
    clock[0] += CFG.PROBE_WINDOW_SECONDS
    assert tracker.tick_now()
    assert _raw(tracker)["state"] == "PROBE" and _raw(tracker)["escalation_level"] == 0
    assert "PROBE_TIMEOUT_ESCALATED" not in _journal(tracker)

def test_flush_terminal_resets_transport_attempt_of_reused_handler() -> None:
    handler = SimpleNamespace(_terminal_pending=None, _transport_attempt=None)
    begin_attempt(handler, object())
    assert handler._transport_attempt is not None
    flush_terminal(SimpleNamespace(handler=handler, host=None))
    assert handler._transport_attempt is None
