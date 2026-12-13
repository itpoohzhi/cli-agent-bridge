'''L1 tests for pure capability cache policies.'''

from __future__ import annotations

from dataclasses import replace

import pytest

from core.capability_cache_policy import (
    CapabilityCacheConfig,
    CapabilityEntry,
    CapabilityEvent as Event,
    CapabilityState as State,
    CatalogScope,
    evaluate_capability_transition,
    evict_lru_keys,
    is_catalog_observation_stale,
)


@pytest.mark.parametrize(
    ('state', 'event', 'expected_state', 'expected_allow', 'expected_count'),
    (
        (State.UNKNOWN, Event.ORIGIN_ERROR, State.UNKNOWN, True, 0),
        (State.UNKNOWN, Event.CLIENT_400_UNSUPPORTED, State.SOFT_SUSPECT, True, 1),
        (State.UNKNOWN, Event.CATALOG_OK, State.VALID, True, 0),
        (State.UNKNOWN, Event.TTL_EXPIRED, State.UNKNOWN, True, 0),
        (State.SOFT_SUSPECT, Event.ORIGIN_ERROR, State.UNKNOWN, True, 0),
        (
            State.SOFT_SUSPECT,
            Event.CLIENT_400_UNSUPPORTED,
            State.CONFIRMED_MISSING,
            False,
            2,
        ),
        (State.SOFT_SUSPECT, Event.CATALOG_OK, State.VALID, True, 0),
        (State.SOFT_SUSPECT, Event.TTL_EXPIRED, State.UNKNOWN, True, 0),
        (
            State.CONFIRMED_MISSING,
            Event.ORIGIN_ERROR,
            State.CONFIRMED_MISSING,
            False,
            0,
        ),
        (
            State.CONFIRMED_MISSING,
            Event.CLIENT_400_UNSUPPORTED,
            State.CONFIRMED_MISSING,
            False,
            3,
        ),
        (State.CONFIRMED_MISSING, Event.CATALOG_OK, State.VALID, True, 0),
        (State.CONFIRMED_MISSING, Event.TTL_EXPIRED, State.UNKNOWN, True, 0),
        (State.VALID, Event.ORIGIN_ERROR, State.VALID, True, 0),
        (State.VALID, Event.CLIENT_400_UNSUPPORTED, State.SOFT_SUSPECT, True, 1),
        (State.VALID, Event.CATALOG_OK, State.VALID, True, 0),
        (State.VALID, Event.TTL_EXPIRED, State.UNKNOWN, True, 0),
    ),
)
def test_transition_matrix(
    state: State,
    event: Event,
    expected_state: State,
    expected_allow: bool,
    expected_count: int,
) -> None:
    config = CapabilityCacheConfig(enabled=True, reject_threshold=2)
    initial_count = 2 if state is State.CONFIRMED_MISSING else 0
    if state is State.SOFT_SUSPECT:
        initial_count = 1
    entry = CapabilityEntry(state, initial_count, 0.0, 100.0)

    decision = evaluate_capability_transition(entry, event, 10.0, config)

    assert decision.next_entry.state is expected_state
    assert decision.allow_effort is expected_allow
    assert decision.next_entry.reject_count == expected_count
    assert decision.next_entry.updated_at == 10.0


@pytest.mark.parametrize('state', tuple(State))
def test_origin_error_never_confirms_missing(state: State) -> None:
    config = CapabilityCacheConfig(enabled=True)
    entry = CapabilityEntry(state, 2, 0.0, 100.0)

    decision = evaluate_capability_transition(
        entry, Event.ORIGIN_ERROR, 1.0, config
    )

    assert decision.next_entry.reject_count == 0
    if state is State.CONFIRMED_MISSING:
        assert decision.next_entry.state is State.CONFIRMED_MISSING
        assert not decision.allow_effort
    else:
        assert decision.next_entry.state is not State.CONFIRMED_MISSING
        assert decision.allow_effort


def test_unsupported_hysteresis_requires_two_rejections() -> None:
    config = CapabilityCacheConfig(enabled=True, reject_threshold=2)

    first = evaluate_capability_transition(
        None, Event.CLIENT_400_UNSUPPORTED, 100.0, config
    )
    second = evaluate_capability_transition(
        first.next_entry, Event.CLIENT_400_UNSUPPORTED, 101.0, config
    )

    assert first.next_entry.state is State.SOFT_SUSPECT
    assert first.next_entry.reject_count == 1
    assert first.allow_effort
    assert second.next_entry.state is State.CONFIRMED_MISSING
    assert second.next_entry.reject_count == 2
    assert not second.allow_effort


def test_ttl_expiry_resets_to_unknown_and_recovers() -> None:
    config = CapabilityCacheConfig(
        enabled=True,
        soft_ttl_s=10.0,
        confirmed_ttl_s=100.0,
        reject_threshold=2,
    )
    entry = CapabilityEntry(State.VALID, 0, 100.0, 110.0)

    expired = evaluate_capability_transition(
        entry, Event.TTL_EXPIRED, 110.0, config
    )
    rejected_after_expiry = evaluate_capability_transition(
        entry, Event.CLIENT_400_UNSUPPORTED, 110.0, config
    )
    recovered = evaluate_capability_transition(
        expired.next_entry, Event.CATALOG_OK, 111.0, config
    )

    assert expired.next_entry.state is State.UNKNOWN
    assert expired.next_entry.reject_count == 0
    assert expired.allow_effort
    assert rejected_after_expiry.next_entry.state is State.SOFT_SUSPECT
    assert rejected_after_expiry.next_entry.reject_count == 1
    assert recovered.next_entry.state is State.VALID
    assert recovered.allow_effort


def test_stale_while_revalidate_boundaries() -> None:
    assert is_catalog_observation_stale(100.0, 129.999, 30.0, 15.0) == (
        False,
        False,
    )
    assert is_catalog_observation_stale(100.0, 130.0, 30.0, 15.0) == (
        True,
        True,
    )
    assert is_catalog_observation_stale(100.0, 144.999, 30.0, 15.0) == (
        True,
        True,
    )
    assert is_catalog_observation_stale(100.0, 145.0, 30.0, 15.0) == (
        True,
        False,
    )


def test_lru_eviction_is_bounded_and_oldest_first() -> None:
    keys = tuple(
        CatalogScope(f'sha-{index}', 'account', 'model', 'high')
        for index in range(300)
    )

    evicted = evict_lru_keys(keys, max_entries=256)

    assert len(evicted) == 44
    assert evicted[0] == keys[0]
    assert evicted[-1] == keys[43]
    assert len(evict_lru_keys(keys[:257], max_entries=1000)) == 1


def test_catalog_scope_identity_isolation() -> None:
    base = CatalogScope('sha-a', 'account-a', 'model-a', 'high')
    scopes = (
        base,
        replace(base, binary_sha256='sha-b'),
        replace(base, account_scope='account-b'),
    )

    assert len(set(scopes)) == 3


def test_confirmed_missing_expires_before_client_rejection_at_boundary() -> None:
    cfg = CapabilityCacheConfig(enabled=True)
    entry = CapabilityEntry(State.CONFIRMED_MISSING, 2, 0.0, 100.0)

    decision = evaluate_capability_transition(
        entry, Event.CLIENT_400_UNSUPPORTED, now=100.0, config=cfg
    )

    assert decision.next_entry.state == State.SOFT_SUSPECT
    assert decision.next_entry.reject_count == 1


def test_disabled_cache_is_pass_through() -> None:
    entry = CapabilityEntry(State.VALID, 0, 0.0, 100.0)

    decision = evaluate_capability_transition(
        entry, Event.CATALOG_OK, 10.0, CapabilityCacheConfig()
    )

    assert decision.next_entry == entry
    assert decision.allow_effort
    assert decision.degraded_reason == 'capability_cache_disabled'
