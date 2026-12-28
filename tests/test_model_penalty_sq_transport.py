"""Регрессионные тесты SQ-транспорта legacy ModelPenaltyTracker."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import final

import pytest

from core.model_penalty import ModelPenaltyTracker
from core.quarantine_outcome import QuarantineOutcome, apply_outcome
from core.quarantine_v2_format import wire_bridge_tracker
from core.sq_composition import SlidingQuarantineRuntime, reset_runtime_for_tests
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_types import ConfigSnapshot, HealthState, Outcome, PairKey

@dataclass
class _Clock:
    now_s: float = 1_750_000_000.0

    def __call__(self) -> float:
        return self.now_s

@dataclass
class _Harness:
    tracker: ModelPenaltyTracker
    runtime: SlidingQuarantineRuntime
    clock: _Clock
    calls: list[tuple[PairKey, Outcome, float | None]]

@final
class _BackendAdapter:
    id: str

    def __init__(self, transport_id: str) -> None:
        self.id = transport_id

@final
class _Backends:
    _mapping: dict[str, str]

    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping

    def adapter_for_model(self, model_id: str) -> _BackendAdapter | None:
        transport = self._mapping.get(model_id)
        return _BackendAdapter(transport) if transport is not None else None

def _wire(tracker: ModelPenaltyTracker, mapping: dict[str, str]) -> None:
    wire_bridge_tracker(tracker, lambda: _Backends(mapping))

def _spy_on_outcomes(
    runtime: SlidingQuarantineRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[PairKey, Outcome, float | None]]:
    """Перехватывает вызовы runtime, сохраняя реальную обработку исходов."""
    calls: list[tuple[PairKey, Outcome, float | None]] = []
    original = runtime.record_outcome

    def record_spy(
        pair: PairKey,
        outcome: Outcome,
        now_s: float | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        calls.append((pair, outcome, retry_after_s))
        original(pair, outcome, now_s, retry_after_s)

    monkeypatch.setattr(runtime, "record_outcome", record_spy)
    return calls

def _configure_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: _Clock,
    failure_threshold: int,
) -> tuple[
    SlidingQuarantineRuntime, list[tuple[PairKey, Outcome, float | None]]
]:
    """Создаёт изолированный runtime с детерминированными часами и конфигом."""
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_ENABLED", "false")
    monkeypatch.setenv("BRIDGE_SLIDING_QUARANTINE_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("BRIDGE_SQ_CHECKPOINT_PATH", str(tmp_path / "checkpoint.json"))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dynamic.json"))
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_DEFAULT_TRANSPORT", "bridge")
    monkeypatch.setattr("core.sq_composition.time.time", clock)
    config = ConfigSnapshot(
        enabled=True, failure_threshold=failure_threshold, quarantine_ttl_s=120.0
    )
    adapter = SlidingQuarantineConfigAdapter()

    def current_config(now_s: float | None = None) -> ConfigSnapshot:
        del now_s
        return config

    monkeypatch.setattr(adapter, "current", current_config)
    runtime = SlidingQuarantineRuntime(config_adapter=adapter)
    reset_runtime_for_tests(runtime)
    calls = _spy_on_outcomes(runtime, monkeypatch)
    return runtime, calls

@contextmanager
def _build_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_threshold: int = 1,
) -> Iterator[_Harness]:
    """Изолированный SQ runtime без сети, sleep и общего cache."""
    clock = _Clock()
    runtime, calls = _configure_runtime(tmp_path, monkeypatch, clock, failure_threshold)
    tracker = ModelPenaltyTracker(
        tmp_path / "penalties.json", max_start_fails=1, cooldown_seconds=120.0
    )
    try:
        yield _Harness(tracker, runtime, clock, calls)
    finally:
        reset_runtime_for_tests(None)
        runtime.stop()

@pytest.fixture
def sq_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    """Фикстура с порогом карантина по умолчанию."""
    with _build_harness(tmp_path, monkeypatch) as harness:
        yield harness

@pytest.mark.parametrize(
    ("status_code", "error_reason", "expected_outcome"),
    [
        (429, "http_429", Outcome.FAIL_429),
        (503, "http_503", Outcome.FAIL_OTHER),
    ],
)
def test_apply_outcome_uses_real_transport_and_is_idempotent(
    sq_harness: _Harness,
    status_code: int,
    error_reason: str,
    expected_outcome: Outcome,
) -> None:
    tracker = sq_harness.tracker
    _wire(tracker, {"claude-opus-5-5": "claude-p"})
    outcome = QuarantineOutcome(
        model_id="claude-opus-5-5",
        request_id=f"req-{status_code}",
        transport="claude-p",
        status=status_code,
        error_reason=error_reason,
        quota_reset_seconds=120.0,
    )
    host = SimpleNamespace(_PENALTY_TRACKER=tracker)

    apply_outcome(host, outcome)

    pair = PairKey(outcome.model_id, outcome.transport)
    assert sq_harness.calls == [(pair, expected_outcome, 120.0)]
    record = sq_harness.runtime.owner.snapshot(pair)
    assert record is not None
    assert record.consecutive_failures == 1
    assert sq_harness.runtime.owner.snapshot(PairKey(outcome.model_id, "bridge")) is None
    assert tracker.record_terminal_outcome(outcome) is False

    apply_outcome(host, outcome)

    assert len(sq_harness.calls) == 1
    assert record.consecutive_failures == 1
    assert tracker.get_model_status(outcome.model_id)["is_penalized"] is True

def test_apply_outcome_success_uses_real_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _build_harness(tmp_path, monkeypatch, failure_threshold=2) as sq_harness:
        tracker = sq_harness.tracker
        _wire(tracker, {"m": "codex"})
        host = SimpleNamespace(_PENALTY_TRACKER=tracker)
        failure = QuarantineOutcome("m", "failure", "codex", 503, "http_503", None)
        success = QuarantineOutcome("m", "success", "codex", 200, "", None)
        pair = PairKey("m", "codex")

        apply_outcome(host, failure)
        record = sq_harness.runtime.owner.snapshot(pair)
        assert record is not None
        assert record.consecutive_failures == 1
        assert tracker.is_penalized("m") == (False, 0.0)

        apply_outcome(host, success)
        assert sq_harness.calls == [
            (pair, Outcome.FAIL_OTHER, None),
            (pair, Outcome.SUCCESS, None),
        ]
        record = sq_harness.runtime.owner.snapshot(pair)
        assert record is not None
        assert record.consecutive_failures == 0
        assert tracker.is_penalized("m") == (False, 0.0)
        assert sq_harness.runtime.owner.snapshot(PairKey("m", "bridge")) is None

def test_apply_outcome_success_while_quarantined_forwards_real_transport(
    sq_harness: _Harness,
) -> None:
    tracker = sq_harness.tracker
    _wire(tracker, {"m": "codex"})
    host = SimpleNamespace(_PENALTY_TRACKER=tracker)
    failure = QuarantineOutcome("m", "failure", "codex", 503, "http_503", None)
    success = QuarantineOutcome("m", "success", "codex", 200, "", None)
    pair = PairKey("m", "codex")

    apply_outcome(host, failure)
    assert tracker.is_penalized("m")[0] is True
    apply_outcome(host, success)
    assert sq_harness.calls == [
        (pair, Outcome.FAIL_OTHER, None),
        (pair, Outcome.SUCCESS, None),
    ]
    record = sq_harness.runtime.owner.snapshot(pair)
    assert record is not None
    assert (
        record.state, record.consecutive_failures, record.recovery_generation
    ) == (HealthState.LIVE, 0, 1)
    assert tracker.is_penalized("m")[0] is False
    assert sq_harness.runtime.owner.snapshot(PairKey("m", "bridge")) is None

    tracker.unpenalize_model("m")
    assert tracker.is_penalized("m")[0] is False
    assert sq_harness.runtime.owner.snapshot(PairKey("m", "bridge")) is None

def test_resolver_drives_status_penalty_and_unban(sq_harness: _Harness) -> None:
    tracker = sq_harness.tracker
    _wire(tracker, {"claude-opus-5-5": "claude-p"})

    _ = tracker.record_start_failure("claude-opus-5-5")

    pair = PairKey("claude-opus-5-5", "claude-p")
    assert sq_harness.calls[-1][0] == pair
    assert tracker.is_penalized("claude-opus-5-5")[0] is True
    assert tracker.get_model_status("claude-opus-5-5")["is_penalized"] is True

    tracker.unpenalize_model("claude-opus-5-5")

    assert tracker.is_penalized("claude-opus-5-5")[0] is False
    assert tracker.get_model_status("claude-opus-5-5")["is_penalized"] is False
    assert sq_harness.runtime.owner.snapshot(PairKey("claude-opus-5-5", "bridge")) is None

@pytest.mark.parametrize(
    ("model_id", "transport", "expected_transport"),
    [
        ("m|custom", None, "custom"),
        ("m", "codex", "codex"),
        ("m|custom", "codex", "custom"),
    ],
)
def test_explicit_transport_has_priority(
    sq_harness: _Harness,
    model_id: str,
    transport: str | None,
    expected_transport: str,
) -> None:
    tracker = sq_harness.tracker
    _wire(tracker, {"m": "agy"})

    _ = tracker.record_start_failure(model_id, transport=transport)

    assert sq_harness.calls[-1][0] == PairKey("m", expected_transport)
    status = tracker.get_model_status(model_id, transport=transport)
    assert status["is_penalized"] is True
    assert tracker.is_penalized(model_id, transport=transport)[0] is True

    tracker.unpenalize_model(model_id, transport=transport)

    assert tracker.is_penalized(model_id, transport=transport)[0] is False

@pytest.mark.parametrize(
    ("model_id", "transport"),
    [
        ("claude-opus-5-5", "claude-p-bridge-http"),
        ("claude-opus-5-5|claude-p-bridge-http", None),
        ("claude-opus-5-5", None),
    ],
)
def test_bridge_http_transport_uses_canonical_pair(
    sq_harness: _Harness,
    model_id: str,
    transport: str | None,
) -> None:
    tracker = sq_harness.tracker
    _wire(tracker, {"claude-opus-5-5": "claude-p-bridge-http"})

    assert tracker.record_start_failure(model_id, transport=transport)[0] is True

    pair = PairKey("claude-opus-5-5", "claude-p")
    assert sq_harness.calls[-1][0] == pair
    status = tracker.get_model_status(model_id, transport=transport)
    assert status["is_penalized"] is True
    assert (
        sq_harness.runtime.owner.snapshot(
            PairKey("claude-opus-5-5", "claude-p-bridge-http")
        )
        is None
    )

@pytest.mark.parametrize("transport", ["", "a|b", "*"])
def test_invalid_explicit_transport_falls_back_to_resolver(
    sq_harness: _Harness,
    transport: str,
) -> None:
    tracker = sq_harness.tracker
    _wire(tracker, {"m": "agy"})

    _ = tracker.record_start_failure("m", transport=transport)

    assert sq_harness.calls[-1][0] == PairKey("m", "agy")

def test_invalid_embedded_transport_falls_back_to_explicit(
    sq_harness: _Harness,
) -> None:
    tracker = sq_harness.tracker
    _wire(tracker, {"m": "agy"})

    _ = tracker.record_start_failure("m|bad|x", transport="codex")

    assert sq_harness.calls[-1][0] == PairKey("m", "codex")

def test_resolver_failure_falls_back_without_raising(sq_harness: _Harness) -> None:
    tracker = sq_harness.tracker

    def broken_resolver(_model: str) -> str | None:
        raise RuntimeError("resolver failed")

    tracker.set_transport_resolver(broken_resolver)
    _ = tracker.record_start_failure("m")

    assert sq_harness.calls[-1][0] == PairKey("m", "bridge")
    assert tracker.get_model_status("m")["is_penalized"] is True
    assert tracker.is_penalized("m")[0] is True

    tracker.unpenalize_model("m")

    assert tracker.is_penalized("m")[0] is False

@pytest.mark.parametrize(
    ("use_resolver", "expected"),
    [(True, "agy"), (False, "fallback")],
)
def test_suffix_only_bridge_http_transport_falls_back(
    sq_harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    use_resolver: bool,
    expected: str,
) -> None:
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_DEFAULT_TRANSPORT", "fallback")
    if use_resolver:
        _wire(sq_harness.tracker, {"m": "agy"})
    else:
        sq_harness.tracker.set_transport_resolver(None)

    result = sq_harness.tracker.record_start_failure(
        "m|-bridge-http", transport="-bridge-http"
    )

    assert result[0] is True
    assert sq_harness.calls[-1][0] == PairKey("m", expected)

@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("fallback", "fallback"),
        ("fallback-bridge-http", "fallback"),
        ("bad|x", "bridge"),
        ("*", "bridge"),
        ("", "bridge"),
        ("-bridge-http", "bridge"),
    ],
)
def test_default_transport_is_sanitized(
    sq_harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
    expected: str,
) -> None:
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_DEFAULT_TRANSPORT", configured)
    sq_harness.tracker.set_transport_resolver(None)

    _ = sq_harness.tracker.record_start_failure("m")

    assert sq_harness.calls[-1][0] == PairKey("m", expected)

@pytest.mark.parametrize("resolved", ["", "a|b", "*", "-bridge-http"])
def test_invalid_resolver_transport_uses_default(
    sq_harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    resolved: str,
) -> None:
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_DEFAULT_TRANSPORT", "fallback")

    def resolver(_model: str) -> str | None:
        return resolved

    sq_harness.tracker.set_transport_resolver(resolver)
    _ = sq_harness.tracker.record_start_failure("m")

    assert sq_harness.calls[-1][0] == PairKey("m", "fallback")

@pytest.mark.parametrize(
    ("quota_reset_seconds", "expected"),
    [
        (None, None),
        (0.0, 0.0),
        (float("nan"), None),
        (float("inf"), None),
        (-float("inf"), None),
        (-5.0, None),
        (True, None),
    ],
)
def test_quota_reset_validation(
    sq_harness: _Harness,
    quota_reset_seconds: float | None,
    expected: float | None,
) -> None:
    _ = sq_harness.tracker.record_start_failure("m", quota_reset_seconds=quota_reset_seconds)

    assert sq_harness.calls[-1][2] == expected

@final
class _DisabledRuntime:
    def is_enabled(self) -> bool:
        return False

def _assert_legacy_storage(storage: Path) -> None:
    payload: object = json.loads(storage.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    assert "model" in payload
    assert "model|codex" not in payload

def test_sq_disabled_preserves_legacy_json_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("core.model_penalty.get_runtime", lambda: _DisabledRuntime())
    storage = tmp_path / "penalties.json"
    tracker = ModelPenaltyTracker(storage, max_start_fails=1, cooldown_seconds=120.0)
    result = tracker.record_start_failure(
        "Model", "http_429", 120.0, transport="codex", request_id="direct"
    )
    assert result[0] is True
    _assert_legacy_storage(storage)
    assert tracker.get_model_status("Model")["is_penalized"] is True
    assert tracker.is_penalized("Model")[0] is True

    tracker.record_start_success("Model", transport="codex", request_id="direct-success")
    assert tracker.get_model_status("Model")["fails"] == 0
    assert tracker.is_penalized("Model")[0] is False

    host = SimpleNamespace(_PENALTY_TRACKER=tracker)
    apply_outcome(
        host,
        QuarantineOutcome("Model", "legacy-failure", "codex", 429, "http_429", 120.0),
    )
    _assert_legacy_storage(storage)

    apply_outcome(
        host,
        QuarantineOutcome("Model", "legacy-success", "codex", 200, "", None),
    )
    assert tracker.get_model_status("Model")["fails"] == 0
    assert tracker.is_penalized("Model")[0] is False

    _ = tracker.record_start_failure("Model", "http_503")
    tracker.unpenalize_model("Model", transport="codex")
    assert tracker.is_penalized("Model")[0] is False
