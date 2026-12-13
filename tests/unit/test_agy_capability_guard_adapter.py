"""Deterministic adapter checks without subprocesses, sockets, or sleeps."""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bridges" / "agy-bridge"))

from agy_runtime import capability_guard as guard  # noqa: E402
from agy_runtime import effort_reject_fallback as fallback  # noqa: E402
from agy_runtime.live_catalog_guard import admit_agy_request  # noqa: E402
from core.agy_catalog_probe import AgyCatalogProbe, CatalogProbeConfig, CatalogScope  # noqa: E402
from core.capability_cache_policy import (  # noqa: E402
    CapabilityCacheConfig,
    CapabilityEvent,
    CapabilityState,
    CatalogScope as CapabilityScope,
)


@pytest.fixture(autouse=True)
def reset_caches(monkeypatch):
    monkeypatch.setenv("AGY_CAPABILITY_POLICY_V2", "0")
    fallback.clear_effort_rejections()
    yield
    fallback.clear_effort_rejections()


def test_legacy_is_exact_and_has_no_v2_side_effects(monkeypatch):
    monkeypatch.setenv("AGY_BRIDGE_EFFORT_REJECT_FALLBACK_ENABLED", "1")
    with patch.object(guard._DEFAULT_GUARD, "record_event") as record:
        fallback.record_effort_rejection(" model ", " HIGH ")
        assert fallback.is_effort_rejected("model", "high")
        assert fallback.resolve_effort_with_fallback("model", "high", "user") == (
            "off", "effort_reject_fallback",
        )
        record.assert_not_called()
    assert guard._DEFAULT_GUARD.size() == 0
    for index in range(fallback._REJECTED_PAIRS_MAX):
        fallback.record_effort_rejection(str(index), "high")
    assert not fallback.is_effort_rejected("model", "high")
    fallback.clear_effort_rejections()
    assert not fallback.is_effort_rejected("0", "high")


def test_v2_hysteresis_origin_and_restartless_switch(monkeypatch):
    monkeypatch.setenv("AGY_CAPABILITY_POLICY_V2", "1")
    first = guard.record_scoped_effort_event("model", "high")
    assert first.next_entry.state is CapabilityState.SOFT_SUSPECT
    assert not fallback.is_effort_rejected("model", "high")
    fallback.record_effort_rejection("model", "high")
    assert fallback.is_effort_rejected("model", "high")
    for _ in range(4):
        fallback.record_effort_rejection("origin", "high", is_origin_error=True)
    assert not fallback.is_effort_rejected("origin", "high")
    fallback.record_effort_rejection("interrupted", "high")
    fallback.record_effort_rejection("interrupted", "high", is_origin_error=True)
    fallback.record_effort_rejection("interrupted", "high")
    assert not fallback.is_effort_rejected("interrupted", "high")
    assert not fallback._REJECTED_PAIRS
    monkeypatch.setenv("AGY_CAPABILITY_POLICY_V2", "0")
    assert not fallback.is_effort_rejected("model", "high")
    fallback.clear_effort_rejections()
    assert guard._DEFAULT_GUARD.size() == 0


def test_scope_isolation_ttl_and_scoped_resolution(monkeypatch):
    monkeypatch.setenv("AGY_CAPABILITY_POLICY_V2", "1")
    monkeypatch.setenv("AGY_CAPABILITY_CONFIRMED_TTL_S", "10")
    monkeypatch.setenv("AGY_BRIDGE_EFFORT_REJECT_FALLBACK_ENABLED", "1")
    clock = [100.0]
    monkeypatch.setattr(guard.time, "monotonic", lambda: clock[0])
    for _ in range(2):
        fallback.record_effort_rejection(
            "model", "high", catalog_scope=("sha", "a"),
        )
    assert fallback.is_effort_rejected(
        "model", "high", scope_binary_sha="sha", scope_account="a",
    )
    assert not fallback.is_effort_rejected(
        "model", "high", scope_binary_sha="sha", scope_account="b",
    )
    assert not fallback.is_effort_rejected(
        "model", "high", scope_binary_sha="other", scope_account="a",
    )
    assert fallback.resolve_effort_with_fallback(
        "model", "high", "user", scope=("sha", "a"),
    ) == ("off", "effort_reject_fallback")
    clock[0] = 110.0
    assert not fallback.is_effort_rejected(
        "model", "high", scope_binary_sha="sha", scope_account="a",
    )


def test_lru_and_hard_capacity():
    config = CapabilityCacheConfig(enabled=True, max_entries=2)
    cache = guard.CapabilityGuard(config)
    scopes = [CapabilityScope("sha", str(i), "model", "high") for i in range(257)]
    for scope in scopes[:2]:
        cache.record_event(scope, CapabilityEvent.CLIENT_400_UNSUPPORTED, 0)
    cache.is_effort_confirmed_missing(scopes[0], 1)
    cache.record_event(scopes[2], CapabilityEvent.CLIENT_400_UNSUPPORTED, 1)
    decision = cache.record_event(scopes[1], CapabilityEvent.CLIENT_400_UNSUPPORTED, 2)
    assert decision.next_entry.state is CapabilityState.SOFT_SUSPECT
    assert cache.size() == 2
    cache = guard.CapabilityGuard(replace(config, max_entries=999))
    for scope in scopes:
        cache.record_event(scope, CapabilityEvent.ORIGIN_ERROR, 0)
    assert cache.size() == 256


def test_capability_settings_and_minimum_hysteresis():
    assert not guard.capability_policy_v2_enabled({})
    config = guard.capability_config_from_env({
        "AGY_CAPABILITY_POLICY_V2": "1",
        "AGY_CAPABILITY_SOFT_TTL_S": "4",
        "AGY_CAPABILITY_CONFIRMED_TTL_S": "9",
        "AGY_CAPABILITY_REJECT_THRESHOLD": "1",
        "AGY_CAPABILITY_MAX_ENTRIES": "999",
        "AGY_CAPABILITY_STALE_GRACE_S": "7",
    })
    assert config == CapabilityCacheConfig(True, 4, 9, 2, 256, 7)
    assert guard.capability_config_from_env({
        "AGY_CAPABILITY_SOFT_TTL_S": "nan",
    }).soft_ttl_s == CapabilityCacheConfig().soft_ttl_s


def test_catalog_environment_fields():
    config = CatalogProbeConfig.from_env({
        "AGY_CATALOG_CIRCUIT_THRESHOLD": "7",
        "AGY_CATALOG_CIRCUIT_COOLDOWN_S": "8.5",
        "AGY_CATALOG_MAX_SCOPES": "9",
        "AGY_CATALOG_WAIT_TIMEOUT_S": "2.5",
        "AGY_CATALOG_STALE_GRACE_S": "3.5",
        "AGY_LIVE_CATALOG_MAX_OUTPUT_BYTES": "4096",
    })
    assert (config.circuit_threshold, config.circuit_cooldown_s) == (7, 8.5)
    assert (config.max_scopes, config.wait_timeout_s, config.stale_grace_s) == (9, 2.5, 3.5)
    assert config.max_output_bytes == 4096
    assert CatalogProbeConfig.from_env({}).stale_grace_s == 15.0


def test_background_expiration_and_v2_grace(monkeypatch):
    clock = [100.0]
    scope = CatalogScope("host", None, "sha", "account")
    probe = AgyCatalogProbe(
        runner=lambda *_: (0, "advertised-high\n"),
        clock=lambda: clock[0],
        config=CatalogProbeConfig(
            positive_ttl_s=10, stale_grace_s=5, background_refresh=True,
        ),
    )
    assert probe.get(scope, force=True).status == "ok"
    policy = {"efforts": ("high",), "default_effort": "high"}
    with patch.object(probe, "_start_refresh", return_value=False):
        clock[0] = 110.0
        assert probe.get(scope).status == "ok"
        legacy = admit_agy_request(
            model_id="allowlisted", requested_effort="high", scope=scope,
            probe=probe, static_policy=policy,
        )
        assert legacy.http_status == 503
        monkeypatch.setenv("AGY_CAPABILITY_POLICY_V2", "1")
        grace = admit_agy_request(
            model_id="allowlisted", requested_effort="high", scope=scope,
            probe=probe, static_policy=policy,
        )
        assert not grace.allowed and grace.http_status == 503
        assert grace.catalog_status == "ok"
        clock[0] = 115.0
        assert probe.get(scope).status == "stale"
        assert probe.get_stale_observation(scope) is None
    probe.close(0)


def test_production_effort_rejection_uses_catalog_scope(monkeypatch):
    from agy_runtime.effort_reject_fallback import (
        clear_effort_rejections_for_tests,
        preflight_agy_request,
        record_effort_rejection,
    )

    monkeypatch.setenv("AGY_CAPABILITY_POLICY_V2", "1")
    monkeypatch.setenv("AGY_BRIDGE_EFFORT_REJECT_FALLBACK_ENABLED", "1")
    scope_a = CatalogScope("host", None, "sha", "account-a")
    scope_b = CatalogScope("host", None, "sha", "account-b")
    scope_c = CatalogScope("host", None, "sha-other", "account-a")
    probe = AgyCatalogProbe(runner=lambda *_: (0, "model-high\n"))
    clear_effort_rejections_for_tests()
    try:
        record_effort_rejection("model", "high", catalog_scope=scope_a)
        record_effort_rejection("model", "high", catalog_scope=scope_a)
        admissions = [
            preflight_agy_request(
                model_id="model", requested_effort="high", scope=scope,
                probe=probe, static_policy={"efforts": ("high",)},
            )
            for scope in (scope_a, scope_b, scope_c)
        ]
        assert all(admission.allowed for admission in admissions)
        assert admissions[0].effective_effort == "off"
        assert admissions[0].cli_effort_args == ()
        assert admissions[0].effort_source == "effort_reject_fallback"
        assert admissions[1].effective_effort == "high"
        assert admissions[1].cli_effort_args
        assert admissions[2].effective_effort == "high"
        assert admissions[2].cli_effort_args
    finally:
        probe.close(0)
        clear_effort_rejections_for_tests()


def test_fresh_negative_catalog_does_not_consult_stale(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    monkeypatch.setenv("AGY_CAPABILITY_POLICY_V2", "1")
    probe = Mock()
    probe.get.return_value = SimpleNamespace(status="ok", efforts_by_model={})
    probe.get_stale_observation.return_value = SimpleNamespace(
        status="ok", efforts_by_model={"model": ("high",)},
    )
    admission = admit_agy_request(
        model_id="model", requested_effort="high",
        scope=CatalogScope("host", None, "sha", "account"), probe=probe,
        static_policy={"efforts": ("high",), "default_effort": "high"},
    )
    assert not admission.allowed
    assert admission.http_status == 503
    assert admission.error_type == "model_unavailable"
    assert admission.catalog_status == "ok"
    probe.get_stale_observation.assert_not_called()


def test_transient_failure_preserves_grace_catalog(monkeypatch):
    monkeypatch.setenv("AGY_CAPABILITY_POLICY_V2", "1")
    clock = [100.0]
    scope = CatalogScope("host", None, "sha", "account")
    result = [(0, "model-high\n")]
    probe = AgyCatalogProbe(
        runner=lambda *_: result[0], clock=lambda: clock[0],
        config=CatalogProbeConfig(positive_ttl_s=10, stale_grace_s=5),
    )
    assert probe.get(scope).status == "ok"
    result[0] = (1, "temporary failure")
    clock[0] = 110.0
    assert probe.get(scope, force=True).status == "error"
    admission = admit_agy_request(
        model_id="model", requested_effort="high", scope=scope, probe=probe,
        static_policy={"efforts": ("off",)},
    )
    assert admission.allowed and admission.catalog_status == "stale"
    clock[0] = 115.0
    assert probe.get_stale_observation(scope) is None
    probe.close(0)
