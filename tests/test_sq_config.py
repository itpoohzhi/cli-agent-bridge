"""VER-002: independent alias inventory, precedence, strict reload semantics."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from sq_test_support import (
    SqPaths,
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
)

from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_policy import PolicyValidationError, validate_policy_config

pytestmark = pytest.mark.usefixtures("sq_isolation")
LONG = "BRIDGE_SLIDING_QUARANTINE_"
SHORT = "BRIDGE_SQ_"
# Explicit specification inventory; do not derive expected aliases from production.
ALIASES: list[tuple[str, str, object]] = [
    ("enabled", LONG + "ENABLED", True),
    ("enabled", SHORT + "ENABLED", True),
    ("window_s", LONG + "WINDOW_S", 411.0),
    ("window_s", SHORT + "WINDOW_S", 411.0),
    ("error_rate_threshold", LONG + "ERROR_RATE_THRESHOLD", 0.6),
    ("error_rate_threshold", SHORT + "ERROR_RATE_THRESHOLD", 0.6),
    ("min_samples", LONG + "MIN_SAMPLES", 7),
    ("min_samples", SHORT + "MIN_SAMPLES", 7),
    ("failure_threshold", LONG + "FAIL_THRESHOLD", 9),
    ("failure_threshold", SHORT + "FAILURE_THRESHOLD", 9),
    ("quarantine_ttl_s", LONG + "TTL_S", 17.0),
    ("quarantine_ttl_s", SHORT + "QUARANTINE_TTL_S", 17.0),
    ("probe_interval_s", LONG + "PROBE_INTERVAL_S", 19.0),
    ("probe_interval_s", SHORT + "PROBE_INTERVAL_S", 19.0),
    ("probe_deadline_s", SHORT + "PROBE_DEADLINE_S", 2.0),
    ("probe_cleanup_s", SHORT + "PROBE_CLEANUP_S", 3.0),
    ("max_concurrent_probes", SHORT + "MAX_CONCURRENT_PROBES", 3),
    ("max_probe_intents", SHORT + "MAX_PROBE_INTENTS", 12),
    ("queue_timeout_s", SHORT + "QUEUE_TIMEOUT_S", 13.0),
    ("max_pairs", SHORT + "MAX_PAIRS", 16),
    ("max_window_samples", SHORT + "MAX_WINDOW_SAMPLES", 8),
    ("tick_interval_s", SHORT + "TICK_INTERVAL_S", 2.0),
    ("checkpoint_flush_interval_s", SHORT + "CHECKPOINT_FLUSH_INTERVAL_S", 3.0),
    ("probe_max_tokens", SHORT + "PROBE_MAX_TOKENS", 2),
    ("probe_response_max_bytes", SHORT + "PROBE_RESPONSE_MAX_BYTES", 1024),
    ("checkpoint_max_bytes", SHORT + "CHECKPOINT_MAX_BYTES", 4096),
    ("file_lock_timeout_s", SHORT + "FILE_LOCK_TIMEOUT_S", 0.7),
    ("file_lock_poll_s", SHORT + "FILE_LOCK_POLL_S", 0.1),
    ("ticker_join_timeout_s", SHORT + "TICKER_JOIN_TIMEOUT_S", 9.0),
]
Publish = Callable[[object], Path]


@pytest.mark.parametrize(("field", "alias", "value"), ALIASES)
@pytest.mark.parametrize("source", ["environment", "json"])
def test_every_alias(
    field: str,
    alias: str,
    value: object,
    source: str,
    sq_publish_config: Publish,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VER-002: every specified long/short alias works in both sources."""
    if source == "environment":
        monkeypatch.setenv(alias, json.dumps(value))
        sq_publish_config({})
    else:
        sq_publish_config({alias: value})
    snapshot = SlidingQuarantineConfigAdapter(stat_ttl_s=0).current()
    assert getattr(snapshot, field) == value


@pytest.mark.parametrize("field", sorted({entry[0] for entry in ALIASES}))
@pytest.mark.parametrize("nested", [False, True])
def test_field_and_nested_support(
    field: str, nested: bool, sq_publish_config: Publish
) -> None:
    """VER-002: operational fields also retain top-level and nested support."""
    value = next(value for name, _, value in ALIASES if name == field)
    payload = {field: value}
    sq_publish_config({"sliding_quarantine": payload} if nested else payload)
    assert getattr(SlidingQuarantineConfigAdapter(0).current(), field) == value


@pytest.mark.parametrize("winner", range(7))
def test_precedence_chain(
    winner: int,
    sq_publish_config: Publish,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VER-002: remove each higher source in turn; all lower sources conflict."""
    data: dict[str, object] = {}
    if winner <= 0:
        data[LONG + "WINDOW_S"] = 101.0
    if winner <= 1:
        data[SHORT + "WINDOW_S"] = 102.0
    if winner <= 2:
        data["window_s"] = 103.0
    if winner <= 3:
        data["sliding_quarantine"] = {"window_s": 104.0}
    if winner <= 4:
        monkeypatch.setenv(LONG + "WINDOW_S", "105.0")
    if winner <= 5:
        monkeypatch.setenv(SHORT + "WINDOW_S", "106.0")
    sq_publish_config(data)
    assert SlidingQuarantineConfigAdapter(0).current().window_s == (
        101.0 + winner if winner < 6 else 300.0
    )


@pytest.mark.parametrize("winner", range(6))
def test_invalid_winner_never_falls_through(
    winner: int,
    sq_publish_config: Publish,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VER-002: invalid precedence winner retains the previous whole snapshot."""
    sq_publish_config({"enabled": True, "window_s": 777.0})
    adapter = SlidingQuarantineConfigAdapter(0)
    before = adapter.current()
    assert before.enabled and before.window_s == 777.0
    data: dict[str, object] = {"enabled": False}
    keys = [LONG + "WINDOW_S", SHORT + "WINDOW_S", "window_s"]
    for index, key in enumerate(keys):
        if index >= winner:
            data[key] = "invalid" if index == winner else 111.0
    if winner <= 3:
        data["sliding_quarantine"] = {"window_s": "invalid" if winner == 3 else 222.0}
    if winner <= 4:
        monkeypatch.setenv(LONG + "WINDOW_S", '"invalid"' if winner == 4 else "333.0")
    monkeypatch.setenv(SHORT + "WINDOW_S", '"invalid"' if winner == 5 else "444.0")
    sq_publish_config(data)
    assert adapter.current() == before


INVALID: list[tuple[str, object]] = [
    ("window_s", True),
    ("min_samples", False),
    ("failure_threshold", True),
    ("error_rate_threshold", True),
    ("window_s", float("nan")),
    ("window_s", float("inf")),
    ("window_s", float("-inf")),
    ("error_rate_threshold", float("nan")),
    ("window_s", 0),
    ("error_rate_threshold", -0.01),
    ("error_rate_threshold", 1.01),
    ("min_samples", 0),
    ("min_samples", 4.5),
    ("failure_threshold", 0),
    ("enabled", "true"),
    ("max_window_samples", 3),
    ("unknown_field", 1),
]


@pytest.mark.parametrize(("field", "value"), INVALID)
def test_invalid_policy_rejected(field: str, value: object) -> None:
    """VER-002: policy rejects strict-type, finite-number and capacity violations."""
    with pytest.raises(PolicyValidationError, match=field):
        validate_policy_config({field: value})


@pytest.mark.parametrize(("field", "value"), INVALID)
def test_invalid_reload_keeps_last_valid(
    field: str,
    value: object,
    sq_publish_config: Publish,
) -> None:
    """VER-002: invalid nested reload cannot partially replace a valid snapshot."""
    sq_publish_config({"enabled": True, "window_s": 421.0})
    adapter = SlidingQuarantineConfigAdapter(0)
    before = adapter.current()
    sq_publish_config({"sliding_quarantine": {"enabled": False, field: value}})
    assert adapter.current() == before


@pytest.mark.parametrize("broken", ["{", "[]", '{"sliding_quarantine": 7}'])
def test_malformed_initial_and_reload(
    broken: str,
    sq_publish_config: Publish,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VER-002: initial malformed state stays disabled; reload retains last valid."""
    monkeypatch.setenv(LONG + "ENABLED", "true")
    path = sq_publish_config({})
    path.write_text(broken, encoding="utf-8")
    adapter = SlidingQuarantineConfigAdapter(0)
    assert adapter.current() == validate_policy_config()
    sq_publish_config({"enabled": True, "min_samples": 8})
    before = adapter.current()
    assert before.enabled and before.min_samples == 8
    path = sq_publish_config({})
    path.write_text(broken, encoding="utf-8")
    assert adapter.current() == before


def test_default_disabled_and_dynamic_toggle(
    sq_isolation: SqPaths,
    sq_publish_config: Publish,
) -> None:
    """VER-002: missing config defaults off; a running adapter observes both toggles."""
    assert not sq_isolation.dynamic_config.exists()
    adapter = SlidingQuarantineConfigAdapter(0)
    assert not adapter.is_enabled()
    for enabled in (True, False, True):
        sq_publish_config({LONG + "ENABLED": enabled})
        assert adapter.is_enabled() is enabled


@pytest.mark.parametrize("threshold", [0.0, 1.0])
def test_valid_numeric_endpoints(threshold: float) -> None:
    """VER-002: threshold endpoints and zero administrative intervals remain valid."""
    config = validate_policy_config(
        {
            "error_rate_threshold": threshold,
            "quarantine_ttl_s": 0,
            "probe_interval_s": 0,
            "min_samples": 4,
            "max_window_samples": 4,
        }
    )
    assert config.error_rate_threshold == threshold
    assert config.quarantine_ttl_s == config.probe_interval_s == 0.0
    assert config.max_window_samples == config.min_samples == 4
