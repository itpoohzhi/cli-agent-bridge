from __future__ import annotations

import hmac
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from core.receipt_v2 import domain_hash
from core.wave2_flags import (
    FLAG_SSE_DIGEST_LEGACY_GRACE,
    FLAG_SSE_DIGEST_MODE,
    grace_enabled,
    resolved_mode,
)


class DigestAction(StrEnum):
    OK = "ok"
    APPEND = "append"
    STALE_REBASELINE = "stale_rebaseline"
    POISON_QUARANTINE = "poison_quarantine"


@dataclass(frozen=True, slots=True)
class DigestDecision:
    action: DigestAction
    reason: str
    is_poison: bool = False
    metric: str = ""


class SseSnapshotChain:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.base_seq = 0
        self.base_digest = ""
        self.seq = 0
        self.digest = ""
        self._step_digests: deque[tuple[int, str]] = deque()

    def append(self, seq: int, kind: str, payload: Any) -> str:
        step = domain_hash("sse_chunk", [seq, kind, payload])
        with self._lock:
            self.digest = domain_hash("sse_chain", [self.digest, seq, step])
            self.seq = seq
            self._step_digests.append((seq, self.digest))
            return self.digest

    def on_evict(self, oldest_available_seq: int) -> None:
        with self._lock:
            while self._step_digests and self._step_digests[0][0] < oldest_available_seq:
                self.base_seq, self.base_digest = self._step_digests.popleft()

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "base_seq": self.base_seq,
                "base_digest": self.base_digest,
                "seq": self.seq,
                "digest": self.digest,
            }

    def verify_against_events(
        self, events: Sequence[tuple[int, str, Any]]
    ) -> bool:
        with self._lock:
            base_seq, digest = self.base_seq, self.base_digest
            current_seq, current_digest = self.seq, self.digest
        expected_seq = base_seq
        for seq, kind, payload in events:
            if seq <= expected_seq:
                return False
            step = domain_hash("sse_chunk", [seq, kind, payload])
            digest = domain_hash("sse_chain", [digest, seq, step])
            expected_seq = seq
        return (
            expected_seq == current_seq
            and isinstance(current_digest, str)
            and current_digest.isascii()
            and hmac.compare_digest(digest, current_digest)
        )


def _decision(
    action: DigestAction, reason: str, poison: bool = False, metric: str = ""
) -> DigestDecision:
    return DigestDecision(action, reason, is_poison=poison, metric=metric)


def _missing_digest(grace: bool) -> DigestDecision:
    if grace:
        return _decision(
            DigestAction.STALE_REBASELINE, "legacy_missing_digest",
            metric="legacy_missing_digest",
        )
    return _decision(
        DigestAction.POISON_QUARANTINE, "missing_digest", True,
        "sse_digest_missing_total",
    )


def _observation_decision(
    mode: str, digest: Any, chain_valid: bool
) -> DigestDecision:
    if mode == "shadow" and digest and not chain_valid:
        return _decision(
            DigestAction.STALE_REBASELINE, "shadow_digest_mismatch",
            metric="sse_digest_shadow_mismatch_total",
        )
    return _decision(DigestAction.OK, "observation_only")


def _parse_seq(raw_seq: object) -> int | None:
    if isinstance(raw_seq, bool):
        return None
    if isinstance(raw_seq, int):
        return raw_seq
    if isinstance(raw_seq, str):
        try:
            return int(raw_seq)
        except ValueError:
            return None
    return None


def _compare_seq(snap_seq: int, buffer_last_seq: int, eff_grace: bool) -> DigestDecision:
    if snap_seq < buffer_last_seq:
        if eff_grace:
            return _decision(
                DigestAction.STALE_REBASELINE, "stale_seq",
                metric="sse_digest_stale_rebaseline_total",
            )
        return _decision(
            DigestAction.POISON_QUARANTINE, "stale_seq", True,
            "sse_digest_stale_poison_total",
        )
    if snap_seq > buffer_last_seq:
        return _decision(DigestAction.APPEND, "snapshot_ahead")
    return _decision(DigestAction.OK, "exact_match")


def evaluate_snapshot_restore(
    snapshot: Mapping[str, Any],
    buffer_last_seq: int,
    *,
    mode: str | None = None,
    grace: bool | None = None,
    chain_valid: bool = True,
) -> DigestDecision:
    eff_mode = resolved_mode(FLAG_SSE_DIGEST_MODE) if mode is None else mode
    eff_grace = grace_enabled(FLAG_SSE_DIGEST_LEGACY_GRACE) if grace is None else grace
    dig = snapshot.get("sse_snapshot_digest")
    if eff_mode in {"off", "shadow"}:
        return _observation_decision(eff_mode, dig, chain_valid)
    if snapshot.get("snapshot_format_version") != 2:
        metric = "legacy_missing_digest" if eff_grace else "off_period_rebaseline_total"
        return _decision(DigestAction.STALE_REBASELINE, metric, metric=metric)
    if not isinstance(dig, Mapping) or not dig.get("digest"):
        return _missing_digest(eff_grace)
    snap_seq = _parse_seq(dig.get("seq", 0))
    if snap_seq is None:
        return _missing_digest(eff_grace)
    if not chain_valid:
        return _decision(
            DigestAction.POISON_QUARANTINE, "digest_mismatch", True,
            "sse_digest_mismatch_total",
        )
    return _compare_seq(snap_seq, buffer_last_seq, eff_grace)
