"""Thread-safe single-writer adapter for continuity claim policy."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass

from core import continuity_claim_policy as policy

_TRUE_VALUES = ("1", "true", "yes", "on")


@dataclass(frozen=True)
class ContinuityAdapterConfig:
    enabled: bool = False
    retry_grace_s: float = 30.0
    max_pending_claims: int = 512


def _flag_bool(name, default="0", environ=None):
    source = os.environ if environ is None else environ
    raw = source.get(name, default) if hasattr(source, "get") else default
    return str(raw).strip().lower() in _TRUE_VALUES


def _flag_float(name, default, environ=None):
    source = os.environ if environ is None else environ
    try:
        raw = source.get(name, default) if hasattr(source, "get") else default
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def continuity_two_phase_enabled(environ=None):
    return _flag_bool("AGY_CONTINUITY_TWO_PHASE", "0", environ)


def honest_termination_v2_enabled(environ=None):
    return _flag_bool("AGY_HONEST_TERMINATION_V2", "0", environ)


def continuity_config_from_env(environ=None):
    return policy.ContinuityPolicyConfig(
        enabled=continuity_two_phase_enabled(environ),
        retry_grace_s=_flag_float("AGY_CONTINUITY_RETRY_GRACE_S", 30.0, environ),
        max_pending_claims=int(
            _flag_float("AGY_CONTINUITY_MAX_PENDING", 512.0, environ)
        ),
    )


class ContinuityIndexAdapter:
    def __init__(self, config=None):
        self._config = config
        self._lock = threading.Lock()
        self._entries: dict[
            tuple[str, str, str, int, str],
            tuple[policy.ClaimKey, policy.ClaimRecord],
        ] = {}

    def _config_for_call(self, environ=None):
        if environ is None and self._config is not None:
            return self._config
        return continuity_config_from_env(environ)

    def _entry_key(self, key, chain_id):
        return key.turn_id, key.retry_key, key.fingerprint, key.epoch, chain_id

    def _find_existing(self, key):
        existing = None
        for stored_key, record in self._entries.values():
            if (stored_key.turn_id, stored_key.retry_key) != (
                key.turn_id,
                key.retry_key,
            ):
                continue
            if stored_key.fingerprint == key.fingerprint:
                return record
            if existing is None:
                existing = record
        return existing

    def claim_or_reuse(
        self, turn_id, retry_key, fingerprint, epoch, now, next_chain_id
    ):
        config = self._config_for_call()
        key = policy.ClaimKey(
            turn_id=turn_id, retry_key=retry_key, fingerprint=fingerprint, epoch=epoch
        )
        if not config.enabled:
            return policy.ClaimDecision(
                policy.ClaimAction.CLAIM_NEW, next_chain_id, None, False
            )
        with self._lock:
            existing = self._find_existing(key)
            decision = policy.evaluate_continuity_claim(
                existing, key, now, config, next_chain_id
            )
            if decision.write_record is not None:
                entry_key = self._entry_key(key, decision.chain_id)
                self._entries[entry_key] = (key, decision.write_record)
            return decision

    def commit(self, turn_id, now):
        if not self._config_for_call().enabled:
            return None
        with self._lock:
            prepared = [
                (entry_key, stored_key, record)
                for entry_key, (stored_key, record) in self._entries.items()
                if stored_key.turn_id == turn_id and record.phase == "prepared"
            ]
            if not prepared:
                return None
            entry_key, stored_key, record = max(
                prepared, key=lambda item: item[2].updated_at
            )
            committed = policy.commit_claim_record(record, now)
            self._entries[entry_key] = (stored_key, committed)
            return committed

    def record_count(self):
        with self._lock:
            return len(self._entries)

    def clear(self):
        if not self._config_for_call().enabled:
            return
        with self._lock:
            self._entries.clear()
