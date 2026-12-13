'''Pure, zero-I/O continuity claim decisions.'''

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


@dataclass(frozen=True)
class ContinuityPolicyConfig:
    enabled: bool = False
    retry_grace_s: float = 30.0
    max_pending_claims: int = 512


@dataclass(frozen=True)
class ClaimKey:
    turn_id: str
    retry_key: str
    fingerprint: str
    epoch: int


@dataclass(frozen=True)
class ClaimRecord:
    chain_id: str
    retry_key: str
    fingerprint: str
    epoch: int
    phase: str
    updated_at: float


class ClaimAction(str, Enum):
    CLAIM_NEW = 'claim_new'
    IDEMPOTENT_REUSE = 'idempotent_reuse'
    FORK_ISOLATE = 'fork_isolate'
    STALE_EPOCH_REJECT = 'stale_epoch_reject'
    EXPIRED_RECLAIM = 'expired_reclaim'


@dataclass(frozen=True)
class ClaimDecision:
    action: ClaimAction
    chain_id: str
    write_record: ClaimRecord | None
    is_self_tombstone: bool


def _write_decision(
    action: ClaimAction,
    key: ClaimKey,
    now: float,
    chain_id: str,
) -> ClaimDecision:
    record = ClaimRecord(
        chain_id,
        key.retry_key,
        key.fingerprint,
        key.epoch,
        'prepared',
        now,
    )
    return ClaimDecision(action, chain_id, record, False)


def evaluate_continuity_claim(
    existing: ClaimRecord | None,
    key: ClaimKey,
    now: float,
    config: ContinuityPolicyConfig,
    next_chain_id: str,
) -> ClaimDecision:
    '''Choose reuse, isolation, rejection, or reclaim without mutating input.'''
    if not config.enabled:
        return ClaimDecision(ClaimAction.CLAIM_NEW, next_chain_id, None, False)
    if existing is not None and key.epoch < existing.epoch:
        return ClaimDecision(
            ClaimAction.STALE_EPOCH_REJECT, existing.chain_id, None, False
        )
    if existing is None or existing.retry_key != key.retry_key:
        return _write_decision(ClaimAction.CLAIM_NEW, key, now, next_chain_id)
    if existing.fingerprint != key.fingerprint:
        return _write_decision(
            ClaimAction.FORK_ISOLATE, key, now, next_chain_id
        )
    if now - existing.updated_at <= config.retry_grace_s:
        return ClaimDecision(
            ClaimAction.IDEMPOTENT_REUSE, existing.chain_id, None, False
        )
    return _write_decision(
        ClaimAction.EXPIRED_RECLAIM, key, now, next_chain_id
    )


def commit_claim_record(record: ClaimRecord, now: float) -> ClaimRecord:
    '''Commit only a prepared record; all other phases are unchanged.'''
    if record.phase != 'prepared':
        return record
    return replace(record, phase='committed', updated_at=now)
