"""Планировщик tick: ремонт, GRACE, амнистия, исход PROBE и heartbeat (AD-005, AD-010)."""

from __future__ import annotations

from .backoff import next_escalation_level, quarantine_duration
from .config import QuarantineConfig
from .context import EngineContext
from .hard_exclude import StaticLayer, load_static_layer
from .journal import JournalRecord, append_journal
from .ledger import Ledger, LedgerError
from .models import LedgerDict, RecordDict, is_valid_ts, validate_now
from .windows import (
    can_close_grace,
    clear_grace_fields,
    clear_probe_fields,
    prune_windows,
    reset_to_live,
)


def _repair_record(
    rec: RecordDict, now: float, cfg: QuarantineConfig, logs: list[JournalRecord]
) -> None:
    if rec["state"] == "QUARANTINE" and not is_valid_ts(rec["quarantine_until"]):
        rec["quarantine_until"] = now + quarantine_duration(rec["escalation_level"], cfg)
        logs.append(JournalRecord(now, "tick", rec["key"], "repaired", "REPAIR_QUARANTINE_UNTIL"))
    elif rec["state"] == "PROBE" and not is_valid_ts(rec["amnesty_at"]):
        rec["amnesty_at"] = now
        logs.append(JournalRecord(now, "tick", rec["key"], "repaired", "REPAIR_PROBE_AMNESTY_AT"))


def _step_grace(
    rec: RecordDict, now: float, cfg: QuarantineConfig, logs: list[JournalRecord]
) -> bool:
    due = rec["landing_due_at"]
    if due is not None and now >= due:
        rec["state"] = "QUARANTINE"
        rec["quarantine_until"] = now + quarantine_duration(rec["escalation_level"], cfg)
        clear_grace_fields(rec)
        clear_probe_fields(rec)
        logs.append(JournalRecord(now, "tick", rec["key"], "transition", "GRACE_TO_QUARANTINE"))
        return True
    if can_close_grace(rec, now, cfg):
        reset_to_live(rec, reset_escalation=False)
        logs.append(JournalRecord(now, "tick", rec["key"], "transition", "GRACE_TO_LIVE"))
        return True
    return False


def _step_amnesty(rec: RecordDict, now: float, logs: list[JournalRecord]) -> bool:
    until = rec["quarantine_until"]
    if until is not None and is_valid_ts(until) and now >= float(until):
        rec["state"] = "PROBE"
        rec["quarantine_until"] = None
        clear_grace_fields(rec)
        clear_probe_fields(rec)
        rec["amnesty_at"] = now
        logs.append(JournalRecord(now, "tick", rec["key"], "transition", "QUARANTINE_TO_PROBE"))
        return True
    return False


def _step_probe_outcome(
    rec: RecordDict, now: float, cfg: QuarantineConfig, logs: list[JournalRecord]
) -> None:
    amnesty = rec["amnesty_at"]
    if (
        amnesty is None
        or not is_valid_ts(amnesty)
        or now < float(amnesty) + float(cfg.PROBE_WINDOW_SECONDS)
    ):
        return
    locked = rec["probe_locked_until"]
    if locked is not None and now < locked:
        return
    if rec["healthy_streak"] >= cfg.HEALTHY_STREAK_REQUIRED:
        reset_to_live(rec, reset_escalation=True)
        logs.append(JournalRecord(now, "tick", rec["key"], "transition", "PROBE_TO_LIVE"))
        return
    if rec["probe_attempted_at"] is None or rec["healthy_streak"] >= 1:
        if rec["probe_extensions"] < cfg.MAX_PROBE_EXTENSIONS:
            rec["amnesty_at"] = now
            rec["probe_extensions"] += 1
            rec["probe_count"] = 0
            rec["probe_locked_until"] = None
            rec["probe_attempted_at"] = None
            logs.append(JournalRecord(now, "tick", rec["key"], "extended", "PROBE_WINDOW_EXTENDED"))
            return
        rec["state"] = "QUARANTINE"
        rec["quarantine_until"] = now + quarantine_duration(rec["escalation_level"], cfg)
        clear_probe_fields(rec)
        logs.append(JournalRecord(now, "tick", rec["key"], "transition", "PROBE_IDLE_REQUARANTINE"))
        return
    new_lvl = next_escalation_level(rec["escalation_level"], cfg)
    rec["escalation_level"] = new_lvl
    rec["state"] = "QUARANTINE"
    rec["quarantine_until"] = now + quarantine_duration(new_lvl, cfg)
    clear_probe_fields(rec)
    logs.append(JournalRecord(now, "tick", rec["key"], "transition", "PROBE_TIMEOUT_ESCALATED"))


def _check_static_shrink(
    data: LedgerDict, layer: StaticLayer, now: float, logs: list[JournalRecord]
) -> None:
    meta = data["meta"]
    prev_count = meta.get("hard_exclude_count", 0)
    prev_digest = meta.get("hard_exclude_digest")
    if prev_digest is not None and (
        layer.count < prev_count or (prev_count > 0 and layer.count == 0)
    ):
        logs.append(
            JournalRecord(
                now,
                "tick",
                None,
                "warning",
                "HARD_EXCLUDE_SHRUNK",
                {"prev_count": prev_count, "new_count": layer.count},
            )
        )
    meta["hard_exclude_digest"] = layer.digest
    meta["hard_exclude_count"] = layer.count


def _apply_tick_tx(
    data: LedgerDict, layer: StaticLayer, now: float, cfg: QuarantineConfig
) -> tuple[bool, list[JournalRecord]]:
    logs: list[JournalRecord] = []
    for rec in data["records"].values():
        if rec["legacy"]:
            continue
        _repair_record(rec, now, cfg, logs)
        prune_windows(rec, now, cfg)
        if rec["state"] == "GRACE":
            _step_grace(rec, now, cfg, logs)
        elif rec["state"] == "QUARANTINE":
            _step_amnesty(rec, now, logs)
        elif rec["state"] == "PROBE":
            _step_probe_outcome(rec, now, cfg, logs)
    data["meta"]["last_tick_at"] = now
    _check_static_shrink(data, layer, now, logs)
    return True, logs


def tick(ctx: EngineContext, now: float) -> bool:
    """Исполняет один шаг планировщика; при fail-closed ошибках не мутирует леджер."""
    ts = validate_now(now)
    layer = load_static_layer(ctx.hard_exclude_path, ctx.model_notes_path)
    if not layer.verified:
        append_journal(
            ctx.state_dir, JournalRecord(ts, "tick", None, "denied", "HARD_EXCLUDE_UNVERIFIED")
        )
        return False
    try:
        logs = Ledger(ctx.state_dir).transact(lambda data: _apply_tick_tx(data, layer, ts, ctx.cfg))
    except LedgerError:
        append_journal(ctx.state_dir, JournalRecord(ts, "tick", None, "denied", "READ_ERROR"))
        return False
    for entry in logs:
        append_journal(ctx.state_dir, entry)
    return True
