"""Машина состояний quarantine-machine v2: record_event и clear (AD-001, AD-002, AD-004, AD-012)."""

from __future__ import annotations

from copy import deepcopy

from .backoff import next_escalation_level, quarantine_duration, quota_duration
from .classify import is_counting_failure, is_ignored_class, normalize_class
from .config import QuarantineConfig
from .context import EngineContext
from .hard_exclude import is_hard_excluded, load_static_layer
from .journal import JournalRecord, append_journal
from .ledger import Ledger, LedgerError
from .models import (
    VALID_SOURCES,
    ClearResult,
    Event,
    LedgerDict,
    RecordDict,
    make_default_record,
    parse_pair_key,
    validate_now,
)
from .windows import (
    can_close_grace,
    clear_grace_fields,
    clear_probe_fields,
    evaluate_grace_trigger,
    reset_to_live,
)


def _enter_quota_quarantine(
    rec: RecordDict, now: float, reset_s: float, cfg: QuarantineConfig
) -> None:
    target = now + quota_duration(reset_s, cfg)
    curr = rec["quarantine_until"] if isinstance(rec["quarantine_until"], (int, float)) else 0.0
    rec["state"] = "QUARANTINE"
    rec["quarantine_until"] = max(float(curr), target)
    clear_probe_fields(rec)
    clear_grace_fields(rec)


def _apply_probe_event(
    rec: RecordDict, event: Event, klass: str, now: float, cfg: QuarantineConfig
) -> tuple[bool, str, str]:
    if event.source != "probe":
        return False, "ignored", "TRAFFIC_IGNORED_IN_PROBE"
    locked = rec["probe_locked_until"]
    if locked is None or now >= locked:
        return False, "ignored", "PROBE_LATE_RESULT_IGNORED"
    rec["last_event_at"] = now
    if klass == "OK_200":
        rec["healthy_streak"] += 1
        rec["last_ok_at"] = now
        if rec["healthy_streak"] >= cfg.HEALTHY_STREAK_REQUIRED:
            reset_to_live(rec, reset_escalation=True)
            return True, "transition", "PROBE_TO_LIVE"
        rec["probe_locked_until"] = None
        return True, "updated", "PROBE_OK_INTERMEDIATE"
    if klass == "QUOTA" and event.quota_reset_seconds is not None:
        _enter_quota_quarantine(rec, now, event.quota_reset_seconds, cfg)
        return True, "transition", "PROBE_QUOTA_QUARANTINE"
    if is_counting_failure(klass):
        new_lvl = next_escalation_level(rec["escalation_level"], cfg)
        rec["escalation_level"] = new_lvl
        rec["state"] = "QUARANTINE"
        rec["quarantine_until"] = now + quarantine_duration(new_lvl, cfg)
        clear_probe_fields(rec)
        clear_grace_fields(rec)
        return True, "transition", "PROBE_FAIL_QUARANTINE"
    return False, "ignored", klass


def _apply_live_or_grace(
    rec: RecordDict, event: Event, klass: str, now: float, cfg: QuarantineConfig
) -> tuple[bool, str, str]:
    rec["last_event_at"] = now
    if klass == "QUOTA" and event.quota_reset_seconds is not None:
        _enter_quota_quarantine(rec, now, event.quota_reset_seconds, cfg)
        return True, "transition", "QUOTA_QUARANTINE"
    if klass == "OK_200":
        rec["last_ok_at"] = now
        if rec["state"] == "GRACE" and can_close_grace(rec, now, cfg):
            reset_to_live(rec, reset_escalation=False)
            return True, "transition", "GRACE_CLOSED_TO_LIVE"
        return True, "updated", "OK_200"
    if is_counting_failure(klass):
        if rec["state"] == "LIVE":
            rec["state"] = "GRACE"
            rec["grace_started_at"] = now
        rec["fail_timestamps"].append(now)
        rec["sparse_fail_timestamps"].append(now)
        trig = evaluate_grace_trigger(rec, now, cfg)
        return True, "updated", f"GRACE_TRIGGER_{trig}" if trig else "GRACE_FAILURE"
    return False, "ignored", klass


def _apply_event_tx(
    data: LedgerDict, event: Event, klass: str, now: float, cfg: QuarantineConfig
) -> tuple[bool, tuple[RecordDict | None, str, str]]:
    existing = data["records"].get(event.key)
    if existing is not None and existing["legacy"]:
        return False, (deepcopy(existing), "ignored", "LEGACY_IGNORED")
    rec = existing if existing is not None else make_default_record(event.key)
    if rec["state"] == "QUARANTINE":
        if klass == "QUOTA" and event.quota_reset_seconds is not None:
            rec["last_event_at"] = now
            _enter_quota_quarantine(rec, now, event.quota_reset_seconds, cfg)
            data["records"][event.key] = rec
            return True, (deepcopy(rec), "updated", "QUOTA_EXTENDED")
        return False, (deepcopy(rec), "ignored", "IGNORED_IN_QUARANTINE")
    if rec["state"] == "PROBE":
        changed, outcome, reason = _apply_probe_event(rec, event, klass, now, cfg)
        if changed:
            data["records"][event.key] = rec
        return changed, (deepcopy(rec), outcome, reason)
    changed, outcome, reason = _apply_live_or_grace(rec, event, klass, now, cfg)
    if changed:
        data["records"][event.key] = rec
    return changed, (deepcopy(rec), outcome, reason)


def record_event(ctx: EngineContext, event: Event, now: float) -> RecordDict | None:
    """Обрабатывает событие с учётом статического слоя, состояния и окна лока PROBE."""
    parse_pair_key(event.key)
    ts = validate_now(now)
    if event.source not in VALID_SOURCES:
        raise ValueError(f"invalid event source: {event.source!r}")
    layer = load_static_layer(ctx.hard_exclude_path, ctx.model_notes_path)
    if not layer.verified:
        append_journal(
            ctx.state_dir,
            JournalRecord(ts, "event", event.key, "denied", "HARD_EXCLUDE_UNVERIFIED"),
        )
        return None
    if is_hard_excluded(layer, event.key):
        append_journal(
            ctx.state_dir, JournalRecord(ts, "event", event.key, "ignored", "HARD_EXCLUDED")
        )
        return None
    klass = normalize_class(event.klass)
    if is_ignored_class(klass):
        append_journal(ctx.state_dir, JournalRecord(ts, "event", event.key, "ignored", klass))
        return None
    try:
        rec, outcome, reason = Ledger(ctx.state_dir).transact(
            lambda data: _apply_event_tx(data, event, klass, ts, ctx.cfg)
        )
    except LedgerError:
        append_journal(ctx.state_dir, JournalRecord(ts, "event", event.key, "denied", "READ_ERROR"))
        return None
    append_journal(ctx.state_dir, JournalRecord(ts, "event", event.key, outcome, reason))
    return rec


def _apply_clear_tx(
    data: LedgerDict, key: str, now: float, reset_escalation: bool
) -> tuple[bool, ClearResult]:
    rec = data["records"].get(key)
    if rec is None:
        return False, ClearResult(cleared=False, reason="NOT_FOUND")
    if rec["legacy"]:
        return False, ClearResult(cleared=False, reason="LEGACY_NOOP")
    reset_to_live(rec, reset_escalation=reset_escalation)
    rec["last_event_at"] = now
    return True, ClearResult(cleared=True, reason="CLEARED")


def clear(ctx: EngineContext, key: str, now: float, reset_escalation: bool = True) -> ClearResult:
    """Операторское снятие состояния в LIVE с обязательным аудитом в journal.jsonl."""
    parse_pair_key(key)
    ts = validate_now(now)
    layer = load_static_layer(ctx.hard_exclude_path, ctx.model_notes_path)
    if not layer.verified:
        append_journal(
            ctx.state_dir, JournalRecord(ts, "clear", key, "denied", "HARD_EXCLUDE_UNVERIFIED")
        )
        return ClearResult(cleared=False, reason="HARD_EXCLUDE_UNVERIFIED")
    if is_hard_excluded(layer, key):
        append_journal(ctx.state_dir, JournalRecord(ts, "clear", key, "denied", "HARD_EXCLUDED"))
        return ClearResult(cleared=False, reason="HARD_EXCLUDED")
    try:
        res = Ledger(ctx.state_dir).transact(
            lambda data: _apply_clear_tx(data, key, ts, reset_escalation)
        )
    except LedgerError:
        append_journal(ctx.state_dir, JournalRecord(ts, "clear", key, "denied", "READ_ERROR"))
        return ClearResult(cleared=False, reason="READ_ERROR")
    outcome = "cleared" if res.cleared else "noop"
    append_journal(
        ctx.state_dir,
        JournalRecord(
            ts, "clear", key, outcome, res.reason, {"reset_escalation": reset_escalation}
        ),
    )
    return res
