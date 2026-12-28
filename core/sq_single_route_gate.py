from __future__ import annotations

import logging
import math
import weakref
from typing import TYPE_CHECKING

from core.drain_policy import MIN_RETRY_AFTER_S

if TYPE_CHECKING:
    from collections.abc import Callable

    from core.sq_episode_policy import EpisodeRecord
    from core.sq_types import ConfigSnapshot, PairKey

_LOG = logging.getLogger(__name__)

def _make_cleanup(
    store: dict[int, tuple[weakref.ref[object], dict[PairKey, float]]],
    ident: int,
) -> Callable[[weakref.ref[object]], None]:
    def _cleanup(ref: weakref.ref[object]) -> None:
        entry = store.get(ident)
        if entry is not None and entry[0] is ref:
            store.pop(ident, None)

    return _cleanup

def _supports_weakref_key(obj: object) -> bool:
    try:
        weakref.ref(obj)
    except TypeError:
        return False
    return True

def _ceil_wait(until_s: float, now_s: float) -> int:
    rem = max(float(MIN_RETRY_AFTER_S), until_s - now_s)
    return max(MIN_RETRY_AFTER_S, math.ceil(rem))

def _first_probe_deadline(record: EpisodeRecord, config: ConfigSnapshot) -> float:
    if (
        record.quarantine_started_at_s == 0.0
        and record.quarantine_until_s > config.quarantine_ceiling_s
    ):
        return record.quarantine_until_s
    first_at = record.quarantine_started_at_s + config.probe_interval_s
    if record.quarantine_until_s > 0.0:
        return min(record.quarantine_until_s, first_at)
    return first_at

def _window_retry_after(
    record: EpisodeRecord,
    effective_last: float,
    now_s: float,
    config: ConfigSnapshot,
) -> int | None:
    if effective_last > 0.0 and effective_last >= record.quarantine_started_at_s:
        if (now_s - effective_last) < config.probe_interval_s:
            return _ceil_wait(effective_last + config.probe_interval_s, now_s)
        return None
    next_at = _first_probe_deadline(record, config)
    if now_s < next_at:
        return _ceil_wait(next_at, now_s)
    return None

class SingleRouteProbeGate:
    """Rate-limits single-route probes to at most one per probe_interval_s."""

    def __init__(self) -> None:
        self._last_probe_at_s: dict[PairKey, float] = {}
        self._request_grants: dict[
            int, tuple[weakref.ref[object], dict[PairKey, float]]
        ] = {}

    def last_probe_at(self, pair: PairKey) -> float:
        return self._last_probe_at_s.get(pair, 0.0)

    def observe_probe(self, pair: PairKey, at_s: float) -> None:
        prev = self._last_probe_at_s.get(pair)
        self._last_probe_at_s[pair] = at_s if prev is None else max(prev, at_s)

    def restore_probe_at(
        self, pair: PairKey, expected_at_s: float, previous_at_s: float
    ) -> None:
        if self._last_probe_at_s.get(pair) != expected_at_s:
            return
        if previous_at_s > 0.0:
            self._last_probe_at_s[pair] = previous_at_s
            return
        self._last_probe_at_s.pop(pair, None)

    def clear(self, pair: PairKey | None = None) -> None:
        if pair is None:
            self._last_probe_at_s.clear()
            self._request_grants.clear()
            return
        self._last_probe_at_s.pop(pair, None)
        for _ref, grants in list(self._request_grants.values()):
            grants.pop(pair, None)

    def _grants_for(self, ingress: object) -> dict[PairKey, float] | None:
        entry = self._request_grants.get(id(ingress))
        if entry is not None and entry[0]() is ingress:
            return entry[1]
        return None

    def _record_grant(self, ingress: object, pair: PairKey, now_s: float) -> None:
        ident = id(ingress)
        entry = self._request_grants.get(ident)
        if entry is not None and entry[0]() is ingress:
            entry[1][pair] = now_s
            return
        ref = weakref.ref(ingress, _make_cleanup(self._request_grants, ident))
        self._request_grants[ident] = (ref, {pair: now_s})

    def can_evaluate(
        self,
        record: EpisodeRecord,
        pair: PairKey,
        now_s: float,
        config: ConfigSnapshot,
        ingress: object | None,
        *,
        quota_remaining_s: float = 0.0,
        respect_quota_signal: bool = True,
    ) -> tuple[bool, int | None, bool]:
        # Активный quota-cooldown блокирует probe без сдвига окна и выдачи grant.
        if (
            respect_quota_signal
            and math.isfinite(quota_remaining_s)
            and quota_remaining_s > 0.0
        ):
            return False, max(MIN_RETRY_AFTER_S, math.ceil(quota_remaining_s)), False
        if ingress is None or not _supports_weakref_key(ingress):
            interval = config.probe_interval_s or MIN_RETRY_AFTER_S
            return False, max(MIN_RETRY_AFTER_S, math.ceil(interval)), False
        effective_last = max(
            self._last_probe_at_s.get(pair, 0.0), record.last_probe_at_s
        )
        grants = self._grants_for(ingress)
        if grants is not None and grants.get(pair) == effective_last:
            return True, None, False
        retry_after = _window_retry_after(record, effective_last, now_s, config)
        if retry_after is not None:
            return False, retry_after, False
        return True, None, True

    def evaluate(
        self,
        record: EpisodeRecord,
        pair: PairKey,
        now_s: float,
        config: ConfigSnapshot,
        ingress: object | None,
        *,
        quota_remaining_s: float = 0.0,
        respect_quota_signal: bool = True,
    ) -> tuple[bool, int | None, bool]:
        allowed, retry_after, granted = self.can_evaluate(
            record,
            pair,
            now_s,
            config,
            ingress,
            quota_remaining_s=quota_remaining_s,
            respect_quota_signal=respect_quota_signal,
        )
        if not allowed or not granted or ingress is None:
            return allowed, retry_after, False
        self._last_probe_at_s[pair] = now_s
        self._record_grant(ingress, pair, now_s)
        _LOG.info(
            "sq_single_route_probe model=%s pair=%s@%s reason=%s outcome=%s",
            pair.model_id,
            pair.model_id,
            pair.transport_id,
            "single_route_probe_window_open",
            "probe_allowed",
        )
        return True, None, True
