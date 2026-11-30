"""Сборщик мусора gc: удаление устаревших legacy/LIVE и очистка GRACE (AD-005(6))."""

from __future__ import annotations

from .config import QuarantineConfig
from .context import EngineContext
from .hard_exclude import load_static_layer
from .journal import JournalRecord, append_journal
from .ledger import Ledger, LedgerError
from .models import LedgerDict, RecordDict, validate_now
from .windows import can_close_grace, reset_to_live


def _is_stale(rec: RecordDict, now: float, threshold: float) -> bool:
    ref_ts = rec["last_event_at"] if rec["last_event_at"] is not None else rec["last_ok_at"]
    if ref_ts is None:
        return True
    return (now - float(ref_ts)) > threshold


def _apply_gc_tx(
    data: LedgerDict, now: float, cfg: QuarantineConfig
) -> tuple[bool, tuple[int, list[JournalRecord]]]:
    logs: list[JournalRecord] = []
    to_delete: list[str] = []
    mutated = False
    for key, rec in data["records"].items():
        if rec["legacy"]:
            if _is_stale(rec, now, float(cfg.LEGACY_TTL_SECONDS)):
                to_delete.append(key)
                logs.append(JournalRecord(now, "gc", key, "deleted", "GC_LEGACY_EXPIRED"))
            continue
        if rec["state"] == "LIVE" and _is_stale(rec, now, float(cfg.GC_THRESHOLD_SECONDS)):
            to_delete.append(key)
            logs.append(JournalRecord(now, "gc", key, "deleted", "GC_LIVE_INACTIVE"))
        elif (
            rec["state"] == "GRACE"
            and can_close_grace(rec, now, cfg)
            and _is_stale(rec, now, float(cfg.GC_THRESHOLD_SECONDS))
        ):
            reset_to_live(rec, reset_escalation=False)
            mutated = True
            logs.append(JournalRecord(now, "gc", key, "transition", "GC_GRACE_TO_LIVE"))
    for key in to_delete:
        del data["records"][key]
        mutated = True
    return mutated, (len(to_delete), logs)


def gc(ctx: EngineContext, now: float) -> int:
    """Удаляет устаревшие legacy/LIVE записи и закрывает старый GRACE без pending."""
    ts = validate_now(now)
    layer = load_static_layer(ctx.hard_exclude_path, ctx.model_notes_path)
    if not layer.verified:
        append_journal(
            ctx.state_dir, JournalRecord(ts, "gc", None, "denied", "HARD_EXCLUDE_UNVERIFIED")
        )
        return 0
    try:
        removed, logs = Ledger(ctx.state_dir).transact(lambda data: _apply_gc_tx(data, ts, ctx.cfg))
    except LedgerError:
        append_journal(ctx.state_dir, JournalRecord(ts, "gc", None, "denied", "READ_ERROR"))
        return 0
    for entry in logs:
        append_journal(ctx.state_dir, entry)
    return removed
