"""Read-only preflight.decide с жёстким fail-closed и режимами enforcing/shadow (AD-007)."""

from __future__ import annotations

from .context import EngineContext
from .hard_exclude import is_hard_excluded, load_static_layer
from .journal import JournalRecord, append_journal
from .ledger import Ledger, LedgerError
from .models import (
    Decision,
    LedgerDict,
    RecordDict,
    is_valid_ts,
    parse_pair_key,
    validate_now,
)


def _is_tick_stale(snap: LedgerDict, now: float, stale_seconds: float) -> bool:
    last_tick = snap["meta"].get("last_tick_at")
    if not is_valid_ts(last_tick):
        return True
    assert isinstance(last_tick, (int, float))
    return (now - float(last_tick)) > stale_seconds


def _decide_dynamic(
    ctx: EngineContext, snap: LedgerDict, rec: RecordDict, now: float, journal: bool = True,
) -> Decision:
    state = rec["state"]
    if state == "QUARANTINE":
        until = rec["quarantine_until"]
        if not is_valid_ts(until):
            return Decision(allowed=False, reason="QUARANTINED_FAIL_CLOSED", would_deny=True)
        assert isinstance(until, (int, float))
        base_reason = "QUARANTINED"
        expired = now >= float(until)
    elif state == "PROBE":
        amnesty = rec["amnesty_at"]
        if not is_valid_ts(amnesty):
            return Decision(allowed=False, reason="QUARANTINED_FAIL_CLOSED", would_deny=True)
        assert isinstance(amnesty, (int, float))
        base_reason = "PROBE_RESERVED"
        expired = now >= float(amnesty) + float(ctx.cfg.PROBE_WINDOW_SECONDS)
    else:
        return Decision(allowed=True, reason="ALLOWED", would_deny=False)

    if ctx.cfg.MODE == "shadow":
        return Decision(allowed=True, reason="SHADOW", would_deny=True)
    if expired and _is_tick_stale(snap, now, float(ctx.cfg.TICK_STALE_SECONDS)):
        if journal:
            append_journal(ctx.state_dir, JournalRecord(
                now, "preflight", rec["key"], "downgraded", "TICK_STALE_DOWNGRADE",
                {"base_reason": base_reason},
            ))
        return Decision(allowed=True, reason="TICK_STALE", would_deny=True)
    return Decision(allowed=False, reason=base_reason, would_deny=True)


def decide(ctx: EngineContext, key: str, now: float, *, journal: bool = True) -> Decision:
    """Принимает решение допуска без мутации леджера по строгому порядку AD-007."""
    parse_pair_key(key)
    ts = validate_now(now)
    layer = load_static_layer(ctx.hard_exclude_path, ctx.model_notes_path)
    if not layer.verified:
        if journal:
            append_journal(
                ctx.state_dir, JournalRecord(ts, "preflight", key, "denied", "HARD_EXCLUDE_UNVERIFIED")
            )
        return Decision(allowed=False, reason="HARD_EXCLUDE_UNVERIFIED", would_deny=True)
    if is_hard_excluded(layer, key):
        return Decision(allowed=False, reason="HARD_EXCLUDED", would_deny=True)
    try:
        snap, rec = Ledger(ctx.state_dir).peek_record(key, read_only=not journal)
    except LedgerError:
        if journal:
            append_journal(ctx.state_dir, JournalRecord(ts, "preflight", key, "denied", "READ_ERROR"))
        return Decision(allowed=False, reason="READ_ERROR", would_deny=True)
    if rec is None or rec["legacy"] or rec["state"] in {"LIVE", "GRACE"}:
        return Decision(allowed=True, reason="ALLOWED", would_deny=False)
    return _decide_dynamic(ctx, snap, rec, ts, journal)
