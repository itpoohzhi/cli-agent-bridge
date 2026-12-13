'''L1 tests for pure continuity claim policies.'''

from __future__ import annotations

import pytest

from core.continuity_claim_policy import (
    ClaimAction,
    ClaimKey,
    ClaimRecord,
    ContinuityPolicyConfig,
    commit_claim_record,
    evaluate_continuity_claim,
)


def _config() -> ContinuityPolicyConfig:
    return ContinuityPolicyConfig(enabled=True, retry_grace_s=30.0)


def _key(
    *,
    retry_key: str = 'retry-a',
    fingerprint: str = 'fingerprint-a',
    epoch: int = 1,
) -> ClaimKey:
    return ClaimKey('turn-a', retry_key, fingerprint, epoch)


def test_identical_retry_within_grace_is_idempotent_reuse() -> None:
    existing = ClaimRecord(
        'chain-old', 'retry-a', 'fingerprint-a', 1, 'committed', 100.0
    )

    decision = evaluate_continuity_claim(
        existing, _key(), 110.0, _config(), 'chain-new'
    )

    assert decision.action is ClaimAction.IDEMPOTENT_REUSE
    assert decision.chain_id == 'chain-old'
    assert decision.write_record is None
    assert not decision.is_self_tombstone


def test_different_tool_calls_fingerprint_forks_without_tombstone() -> None:
    existing = ClaimRecord(
        'chain-old', 'retry-a', 'fingerprint-a', 1, 'prepared', 100.0
    )

    decision = evaluate_continuity_claim(
        existing,
        _key(fingerprint='fingerprint-b'),
        110.0,
        _config(),
        'chain-new',
    )

    assert decision.action is ClaimAction.FORK_ISOLATE
    assert decision.chain_id == 'chain-new'
    assert decision.write_record is not None
    assert decision.write_record.chain_id == 'chain-new'
    assert decision.write_record.fingerprint == 'fingerprint-b'
    assert decision.write_record.phase == 'prepared'
    assert not decision.is_self_tombstone
    assert existing.chain_id == 'chain-old'
    assert existing.fingerprint == 'fingerprint-a'


def test_stale_epoch_is_rejected_without_writes() -> None:
    existing = ClaimRecord(
        'chain-old', 'retry-a', 'fingerprint-a', 2, 'committed', 100.0
    )

    decision = evaluate_continuity_claim(
        existing, _key(epoch=1), 110.0, _config(), 'chain-new'
    )

    assert decision.action is ClaimAction.STALE_EPOCH_REJECT
    assert decision.chain_id == 'chain-old'
    assert decision.write_record is None
    assert not decision.is_self_tombstone


def test_crash_between_prepare_and_commit_can_be_reclaimed() -> None:
    existing = ClaimRecord(
        'chain-old', 'retry-a', 'fingerprint-a', 1, 'prepared', 100.0
    )
    config = _config()

    within_grace = evaluate_continuity_claim(
        existing, _key(), 105.0, config, 'chain-new'
    )
    expired = evaluate_continuity_claim(
        existing, _key(), 131.0, config, 'chain-new'
    )

    assert within_grace.action is ClaimAction.IDEMPOTENT_REUSE
    assert within_grace.write_record is None
    assert expired.action is ClaimAction.EXPIRED_RECLAIM
    assert expired.write_record is not None
    assert expired.write_record.chain_id == 'chain-new'
    assert expired.write_record.phase == 'prepared'
    assert expired.write_record.updated_at == 131.0
    assert not expired.is_self_tombstone

    committed = commit_claim_record(expired.write_record, 132.0)
    assert committed.phase == 'committed'
    assert committed.updated_at == 132.0
    assert expired.write_record.phase == 'prepared'


def test_disabled_policy_performs_zero_writes() -> None:
    existing = ClaimRecord(
        'chain-old', 'retry-a', 'fingerprint-a', 9, 'committed', 100.0
    )

    decision = evaluate_continuity_claim(
        existing,
        _key(epoch=1),
        110.0,
        ContinuityPolicyConfig(enabled=False),
        'chain-new',
    )

    assert decision.action is ClaimAction.CLAIM_NEW
    assert decision.chain_id == 'chain-new'
    assert decision.write_record is None
    assert not decision.is_self_tombstone


def test_new_retry_key_claims_a_new_chain() -> None:
    existing = ClaimRecord(
        'chain-old', 'retry-a', 'fingerprint-a', 1, 'committed', 100.0
    )

    decision = evaluate_continuity_claim(
        existing,
        _key(retry_key='retry-b'),
        110.0,
        _config(),
        'chain-new',
    )

    assert decision.action is ClaimAction.CLAIM_NEW
    assert decision.chain_id == 'chain-new'
    assert decision.write_record is not None
    assert decision.write_record.retry_key == 'retry-b'
    assert not decision.is_self_tombstone


@pytest.mark.parametrize('phase', ('committed', 'released'))
def test_commit_only_transitions_prepared_records(phase: str) -> None:
    record = ClaimRecord(
        'chain-a', 'retry-a', 'fingerprint-a', 1, phase, 100.0
    )

    assert commit_claim_record(record, 200.0) == record
