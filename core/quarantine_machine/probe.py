"""Эксклюзивная выдача пробы acquire_probe под flock(LOCK_EX) (AD-008, CD-004)."""

from __future__ import annotations

import math
from copy import deepcopy

from .config import QuarantineConfig
from .context import EngineContext
from .hard_exclude import is_hard_excluded, load_static_layer
from .journal import JournalRecord, append_journal
from .ledger import Ledger, LedgerError
from .models import LedgerDict, ProbeGrant, parse_pair_key, validate_now
from .probe_lease import bind_probe


def _deny(ctx: EngineContext, ts: float, key: str, reason: str) -> ProbeGrant:
    append_journal(ctx.state_dir, JournalRecord(ts, "acquire_probe", key, "denied", reason))
    return ProbeGrant(granted=False, reason=reason)


def probe_retry_after_seconds(cfg: QuarantineConfig, locked_until: float | None, now: float) -> int:
    """Retry-After при PROBE_IN_PROGRESS: остаток лизы, не меньше PROBE_RETRY_AFTER_FLOOR_SECONDS (AD-004)."""
    remaining = 0 if locked_until is None else math.ceil(locked_until - now)
    return max(int(cfg.PROBE_RETRY_AFTER_FLOOR_SECONDS), remaining)


def _evaluate_probe_slot(
    data: LedgerDict, ctx: EngineContext, key: str, ts: float, request_id: str | None
) -> tuple[bool, ProbeGrant]:
    rec = data["records"].get(key)
    if rec is None or rec["legacy"] or rec["state"] != "PROBE":
        return False, ProbeGrant(granted=False, reason="NOT_IN_PROBE")
    locked_until = rec["probe_locked_until"]
    if locked_until is not None and ts < locked_until:
        return False, ProbeGrant(
            granted=False, reason="PROBE_IN_PROGRESS", probe_locked_until=locked_until
        )
    if rec["probe_count"] >= ctx.cfg.MAX_PROBE_ATTEMPTS:
        return False, ProbeGrant(granted=False, reason="PROBE_EXHAUSTED")
    new_lock = ts + float(ctx.cfg.PROBE_LOCK_SECONDS)
    if request_id:
        bind_probe(rec, request_id, ts, ctx.cfg)  # AD-003: request-bound лиза
    else:
        rec["probe_request_id"] = rec["probe_last_activity_at"] = None  # F-001: чужая лиза не переживает legacy-выдачу
        rec["probe_locked_until"] = new_lock
    rec["probe_count"] += 1
    if rec["probe_attempted_at"] is None:
        rec["probe_attempted_at"] = ts
    rec["last_event_at"] = ts
    return True, ProbeGrant(
        granted=True,
        reason="GRANTED",
        probe_locked_until=new_lock,
        record=deepcopy(rec),
    )


def acquire_probe(
    ctx: EngineContext, key: str, now: float, request_id: str | None = None
) -> ProbeGrant:
    """Выдаёт эксклюзивную пробу только в PROBE в строгом порядке проверок AD-008.

    Необязательный request_id привязывает лизу к запросу (AD-003).
    """
    parse_pair_key(key)
    ts = validate_now(now)
    layer = load_static_layer(ctx.hard_exclude_path, ctx.model_notes_path)
    if not layer.verified:
        return _deny(ctx, ts, key, "HARD_EXCLUDE_UNVERIFIED")
    if is_hard_excluded(layer, key):
        return _deny(ctx, ts, key, "HARD_EXCLUDED")
    try:
        grant = Ledger(ctx.state_dir).transact(
            lambda data: _evaluate_probe_slot(data, ctx, key, ts, request_id)
        )
    except LedgerError:
        return _deny(ctx, ts, key, "READ_ERROR")
    outcome = "granted" if grant.granted else "denied"
    append_journal(ctx.state_dir, JournalRecord(ts, "acquire_probe", key, outcome, grant.reason))
    return grant
