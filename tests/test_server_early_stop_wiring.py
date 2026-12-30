"""L1/L2 wiring tests for early-stop penalty isolation in `server.Handler._record_turn_outcome`."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402

_FLAG = "BRIDGE_EARLY_STOP_ISOLATION_ENABLED"
_MODEL_ID = "gemini-4-neon"


class _FakeLease:
    def __init__(self) -> None:
        self.successes: int = 0
        self.failures: int = 0
        self.discards: list[str] = []

    def record_success(self) -> None:
        self.successes += 1

    def record_failure(self) -> None:
        self.failures += 1

    def record_discard(self, reason: str = "") -> None:
        self.discards.append(reason)


class _SpyPenaltyTracker:
    def __init__(self) -> None:
        self.start_successes: list[str] = []
        self.start_failures: list[tuple[str, str]] = []

    def record_start_success(self, model_id: str) -> None:
        self.start_successes.append(model_id)

    def record_start_failure(self, model_id: str, reason: str) -> None:
        self.start_failures.append((model_id, reason))


def _setup_wiring(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    flag_value: str | None,
) -> tuple[_FakeLease, _SpyPenaltyTracker]:
    monkeypatch.setenv(
        "BRIDGE_DYNAMIC_CONFIG_PATH",
        str(tmp_path / "absent_dynamic_config.json"),
    )
    if flag_value is None:
        monkeypatch.delenv(_FLAG, raising=False)
    else:
        monkeypatch.setenv(_FLAG, flag_value)
    lease = _FakeLease()
    tracker = _SpyPenaltyTracker()
    monkeypatch.setattr(server, "_PENALTY_TRACKER", tracker)
    return lease, tracker


def test_native_tool_early_stop_penalized_when_kill_switch_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Kill-switch default=False preserves status quo: both lease and model are penalized."""
    lease, tracker = _setup_wiring(monkeypatch, tmp_path, flag_value=None)
    out = {"rc": 1, "error": "native_tool_early_stop", "error_kind": "infra_error"}

    server.Handler._record_turn_outcome(cast(Any, lease), out, {"code": 502}, _MODEL_ID)

    assert lease.failures == 1
    assert lease.discards == []
    assert lease.successes == 0
    assert tracker.start_failures == [(_MODEL_ID, "native_tool_early_stop")]
    assert tracker.start_successes == []


@pytest.mark.parametrize("error_kind", ["", "native_tool_early_stop"])
def test_native_tool_early_stop_isolated_when_flag_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error_kind: str
) -> None:
    """With BRIDGE_EARLY_STOP_ISOLATION_ENABLED=true, native_tool_early_stop discards with 0 penalties."""
    lease, tracker = _setup_wiring(monkeypatch, tmp_path, flag_value="true")
    out = {"rc": 1, "error": "native_tool_early_stop", "error_kind": error_kind}

    server.Handler._record_turn_outcome(cast(Any, lease), out, {"code": 502}, _MODEL_ID)

    assert len(lease.discards) == 1
    assert lease.discards[0]
    assert lease.failures == 0
    assert lease.successes == 0
    assert tracker.start_failures == []
    assert tracker.start_successes == []


def test_real_infra_error_still_penalized_when_flag_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Genuine infra_error must still trigger both record_failure and record_start_failure."""
    lease, tracker = _setup_wiring(monkeypatch, tmp_path, flag_value="true")
    out = {"rc": 1, "error": "agy crash", "error_kind": "infra_error"}

    server.Handler._record_turn_outcome(cast(Any, lease), out, {"code": 502}, _MODEL_ID)

    assert lease.failures == 1
    assert lease.discards == []
    assert lease.successes == 0
    assert tracker.start_failures == [(_MODEL_ID, "agy crash")]
    assert tracker.start_successes == []


def test_malformed_tool_call_still_neutral_when_flag_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Neutral format errors remain discarded with 0 model penalties when early-stop isolation is on."""
    lease, tracker = _setup_wiring(monkeypatch, tmp_path, flag_value="true")
    out = {"state": "live_invalidated", "rc": 1, "error_kind": "malformed_tool_call"}

    server.Handler._record_turn_outcome(cast(Any, lease), out, {"code": 502}, _MODEL_ID)

    assert lease.discards == ["malformed_tool_call"]
    assert lease.failures == 0
    assert lease.successes == 0
    assert tracker.start_failures == []
    assert tracker.start_successes == []


def test_infra_error_kind_not_shadowed_by_early_stop_text_when_flag_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Conflict error_kind='infra_error' + error='native_tool_early_stop' still penalizes (fail-closed)."""
    lease, tracker = _setup_wiring(monkeypatch, tmp_path, flag_value="true")
    out = {"rc": 1, "error": "native_tool_early_stop", "error_kind": "infra_error"}

    server.Handler._record_turn_outcome(cast(Any, lease), out, {"code": 502}, _MODEL_ID)

    assert lease.failures == 1
    assert lease.discards == []
    assert lease.successes == 0
    assert tracker.start_failures == [(_MODEL_ID, "native_tool_early_stop")]
    assert tracker.start_successes == []


def test_http_429_not_shadowed_by_early_stop_text_when_flag_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Conflict http_status=429 + error='native_tool_early_stop' still penalizes as quota failure."""
    lease, tracker = _setup_wiring(monkeypatch, tmp_path, flag_value="true")
    out = {"rc": 1, "http_status": 429, "error": "native_tool_early_stop", "error_kind": ""}

    server.Handler._record_turn_outcome(cast(Any, lease), out, {"code": 429}, _MODEL_ID)

    assert lease.failures == 1
    assert lease.discards == []
    assert lease.successes == 0
    assert tracker.start_failures == [(_MODEL_ID, "native_tool_early_stop")]
    assert tracker.start_successes == []
