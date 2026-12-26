"""Deterministic L1 policy tests for SQ bundle recovery config and backoff."""

from __future__ import annotations

import math
import re
from dataclasses import FrozenInstanceError

import pytest

from core.bridge_env_schema import SQ_THRESHOLD_ENV_DEFAULTS, is_secret_key
from core.sq_bundle_receipt import RecoveryResult
from core.sq_storage_recovery import (
    RECOVERY_BASE_INTERVAL_ENV,
    RECOVERY_CHUNK_BYTES_ENV,
    RECOVERY_DEFAULT_CHUNK_BYTES,
    RECOVERY_DEFAULT_MAX_BACKOFF_S,
    RECOVERY_FLAG_ENV,
    RECOVERY_MAX_BACKOFF_ENV,
    RECOVERY_REASON_CODES,
    RecoveryBackoffState,
    RecoveryConfig,
    initial_retry_deadline,
    is_retry_due,
    load_recovery_config,
    next_retry_state,
    recovery_reason_code,
)

_SAFE_LABEL_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _simulate_persistent_fault(
    config: RecoveryConfig,
    *,
    horizon_s: float,
    jitter_s: float = 0.0,
    start_s: float = 0.0,
) -> list[float]:
    attempts: list[float] = []
    state = initial_retry_deadline(start_s, config)
    while state.next_retry_at_s is not None and state.next_retry_at_s <= start_s + horizon_s:
        due_at = state.next_retry_at_s
        assert not is_retry_due(state, math.nextafter(due_at, -math.inf))
        assert is_retry_due(state, due_at)
        attempts.append(due_at)
        state = next_retry_state(state, due_at, config, jitter_s=jitter_s)
    return attempts


def test_default_config_kill_switch_off_and_ssot_defaults() -> None:
    cfg = load_recovery_config({})
    expected_base = float(SQ_THRESHOLD_ENV_DEFAULTS["BRIDGE_SQ_WORKER_INTERVAL_S"])
    assert cfg.enabled is False
    assert cfg.chunk_bytes == RECOVERY_DEFAULT_CHUNK_BYTES == 65536
    assert cfg.base_interval_s == expected_base == 1.0
    assert cfg.max_backoff_s == RECOVERY_DEFAULT_MAX_BACKOFF_S == 60.0
    assert not hasattr(cfg, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(cfg, "enabled", True)


@pytest.mark.parametrize(
    ("raw_flag", "expected"),
    [
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("Yes", True),
        (" on ", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
        ("", False),
        ("maybe", False),
        ("2", False),
    ],
)
def test_recovery_flag_parsing(raw_flag: str, expected: bool) -> None:
    cfg = load_recovery_config({RECOVERY_FLAG_ENV: raw_flag})
    assert cfg.enabled is expected


def test_restartless_kill_switch_off_on_off_reload() -> None:
    env: dict[str, str] = {}
    assert load_recovery_config(env).enabled is False
    env[RECOVERY_FLAG_ENV] = "true"
    assert load_recovery_config(env).enabled is True
    env[RECOVERY_FLAG_ENV] = "false"
    assert load_recovery_config(env).enabled is False


def test_invalid_env_values_fall_back_to_safe_defaults() -> None:
    env = {
        RECOVERY_FLAG_ENV: "enabled-ish",
        RECOVERY_CHUNK_BYTES_ENV: "-4096",
        RECOVERY_BASE_INTERVAL_ENV: "nan",
        RECOVERY_MAX_BACKOFF_ENV: "inf",
    }
    cfg = load_recovery_config(env)
    assert cfg == RecoveryConfig(
        enabled=False,
        chunk_bytes=RECOVERY_DEFAULT_CHUNK_BYTES,
        base_interval_s=float(SQ_THRESHOLD_ENV_DEFAULTS["BRIDGE_SQ_WORKER_INTERVAL_S"]),
        max_backoff_s=RECOVERY_DEFAULT_MAX_BACKOFF_S,
    )
    zero_env = {
        RECOVERY_CHUNK_BYTES_ENV: "0",
        RECOVERY_BASE_INTERVAL_ENV: "0",
        RECOVERY_MAX_BACKOFF_ENV: "-1.5",
    }
    assert load_recovery_config(zero_env) == cfg


def test_base_interval_precedence_and_max_backoff_floor() -> None:
    from_param = load_recovery_config({}, default_base_interval_s=2.5)
    assert from_param.base_interval_s == 2.5
    assert from_param.max_backoff_s == RECOVERY_DEFAULT_MAX_BACKOFF_S

    from_env = load_recovery_config(
        {RECOVERY_BASE_INTERVAL_ENV: "4.0", RECOVERY_MAX_BACKOFF_ENV: "2.0"},
        default_base_interval_s=2.5,
    )
    assert from_env.base_interval_s == 4.0
    assert from_env.max_backoff_s == 4.0

    fallback_on_bad_env = load_recovery_config(
        {RECOVERY_BASE_INTERVAL_ENV: "not-a-float"},
        default_base_interval_s=3.0,
    )
    assert fallback_on_bad_env.base_interval_s == 3.0

    fallback_on_bad_param = load_recovery_config({}, default_base_interval_s=-1.0)
    assert fallback_on_bad_param.base_interval_s == 1.0


def test_load_recovery_config_reads_os_environ_when_env_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(RECOVERY_FLAG_ENV, "on")
    monkeypatch.setenv(RECOVERY_CHUNK_BYTES_ENV, "16384")
    monkeypatch.setenv(RECOVERY_BASE_INTERVAL_ENV, "0.5")
    monkeypatch.setenv(RECOVERY_MAX_BACKOFF_ENV, "12.0")
    cfg = load_recovery_config()
    assert cfg == RecoveryConfig(
        enabled=True,
        chunk_bytes=16384,
        base_interval_s=0.5,
        max_backoff_s=12.0,
    )


def test_exact_monotonic_backoff_schedule_and_overflow_cap() -> None:
    cfg = load_recovery_config({RECOVERY_FLAG_ENV: "1"})
    state = initial_retry_deadline(100.0, cfg)
    assert state == RecoveryBackoffState(failure_count=0, next_retry_at_s=101.0)
    assert not hasattr(state, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(state, "failure_count", 9)

    observed_delays: list[float] = []
    now = 101.0
    for expected_failures in range(1, 9):
        state = next_retry_state(state, now, cfg)
        assert state.failure_count == expected_failures
        assert state.next_retry_at_s is not None
        observed_delays.append(state.next_retry_at_s - now)
        now = state.next_retry_at_s

    assert observed_delays == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]

    huge = RecoveryBackoffState(failure_count=100_000, next_retry_at_s=now)
    capped = next_retry_state(huge, now, cfg)
    assert capped.failure_count == 100_001
    assert capped.next_retry_at_s == now + cfg.max_backoff_s


def test_deterministic_non_negative_jitter_is_capped_at_max_backoff() -> None:
    cfg = load_recovery_config({RECOVERY_FLAG_ENV: "1"})
    s0 = initial_retry_deadline(0.0, cfg)
    s1 = next_retry_state(s0, 1.0, cfg, jitter_s=0.75)
    assert s1 == RecoveryBackoffState(failure_count=1, next_retry_at_s=3.75)

    s5 = RecoveryBackoffState(failure_count=4, next_retry_at_s=15.0)
    capped = next_retry_state(s5, 15.0, cfg, jitter_s=40.0)
    assert capped == RecoveryBackoffState(failure_count=5, next_retry_at_s=75.0)

    with pytest.raises(ValueError, match="jitter_s"):
        next_retry_state(s0, 1.0, cfg, jitter_s=-0.1)
    with pytest.raises(ValueError, match="jitter_s"):
        next_retry_state(s0, 1.0, cfg, jitter_s=math.nan)
    with pytest.raises(ValueError, match="now_s"):
        initial_retry_deadline(math.inf, cfg)


@pytest.mark.parametrize("jitter_s", [0.0, 0.5, 10.0])
def test_fake_clock_retry_budget_under_persistent_fault(jitter_s: float) -> None:
    cfg = load_recovery_config({RECOVERY_FLAG_ENV: "true"})
    attempts_60 = _simulate_persistent_fault(cfg, horizon_s=60.0, jitter_s=jitter_s)
    attempts_600 = _simulate_persistent_fault(cfg, horizon_s=600.0, jitter_s=jitter_s)

    assert len(attempts_60) <= 5
    assert len(attempts_600) <= 14
    if jitter_s == 0.0:
        assert attempts_60 == [1.0, 3.0, 7.0, 15.0, 31.0]
        assert len(attempts_600) == 14
        assert attempts_600[-1] == 543.0

    steady_state = attempts_600[5:]
    assert len(steady_state) >= 2
    for prev_t, next_t in zip(steady_state, steady_state[1:], strict=False):
        assert next_t - prev_t >= cfg.max_backoff_s
    for start_t in steady_state:
        in_window = [t for t in steady_state if start_t <= t < start_t + 60.0]
        assert len(in_window) <= 1


def test_reason_codes_bounded_complete_and_zero_sensitive_labels() -> None:
    expected_codes = frozenset(m.name.lower() for m in RecoveryResult) | {
        "disabled",
        "no_receipt",
        "generic_unknown",
    }
    assert RECOVERY_REASON_CODES == expected_codes
    for code in RECOVERY_REASON_CODES:
        assert _SAFE_LABEL_RE.fullmatch(code)
        assert "/" not in code
        assert "token" not in code
        assert "secret" not in code
        assert "seal" not in code
        assert "boot" not in code

    for member in RecoveryResult:
        assert recovery_reason_code(member) == member.name.lower()
    assert recovery_reason_code("DISABLED") == "disabled"
    assert recovery_reason_code("no_receipt") == "no_receipt"
    assert recovery_reason_code("/tmp/secret/bundle.json: EPERM") == "generic_unknown"
    assert recovery_reason_code(None) == "generic_unknown"

    for env_key in (
        RECOVERY_FLAG_ENV,
        RECOVERY_CHUNK_BYTES_ENV,
        RECOVERY_BASE_INTERVAL_ENV,
        RECOVERY_MAX_BACKOFF_ENV,
    ):
        assert not is_secret_key(env_key)


def test_validation_rejects_invalid_config_and_backoff_state() -> None:
    with pytest.raises(ValueError, match="chunk_bytes"):
        RecoveryConfig(enabled=False, chunk_bytes=0, base_interval_s=1.0, max_backoff_s=60.0)
    with pytest.raises(ValueError, match="base_interval_s"):
        RecoveryConfig(enabled=False, chunk_bytes=1024, base_interval_s=0.0, max_backoff_s=60.0)
    with pytest.raises(ValueError, match="max_backoff_s"):
        RecoveryConfig(enabled=False, chunk_bytes=1024, base_interval_s=10.0, max_backoff_s=5.0)
    with pytest.raises(ValueError, match="failure_count"):
        RecoveryBackoffState(failure_count=-1, next_retry_at_s=1.0)
    with pytest.raises(ValueError, match="next_retry_at_s"):
        RecoveryBackoffState(failure_count=0, next_retry_at_s=math.nan)
    assert not is_retry_due(RecoveryBackoffState(failure_count=0, next_retry_at_s=None), 10.0)
