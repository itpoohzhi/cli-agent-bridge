"""Pure, conservative merging of legacy HTTP transport ledger identities."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy

from .models import LedgerDict, RecordDict, parse_pair_key


def merge_alias_record(key: str, canonical: RecordDict | None, alias: RecordDict) -> RecordDict:
    """Keep enforcement, failure history and an intact longest probe reservation."""
    if canonical is None:
        merged = deepcopy(alias)
    else:
        order = {"LIVE": 0, "GRACE": 1, "PROBE": 2, "QUARANTINE": 3}
        winner = max((canonical, alias), key=lambda r: (not r["legacy"], order[r["state"]]))
        merged = deepcopy(winner)
        for field in ("quarantine_until", "amnesty_at", "last_event_at"):
            values = [value for r in (canonical, alias) if (value := r[field]) is not None]
            merged[field] = max(values) if values else None
        for field in ("escalation_level", "probe_count", "probe_extensions"):
            merged[field] = max(canonical[field], alias[field])
        for field in ("fail_timestamps", "sparse_fail_timestamps"):
            merged[field] = sorted((Counter(canonical[field]) | Counter(alias[field])).elements())
        fails = [r["legacy_fails"] for r in (canonical, alias) if r["legacy_fails"] is not None]
        merged["legacy_fails"] = max(fails) if fails else None
        lease = max((canonical, alias), key=lambda r: r["probe_locked_until"] or 0)
        merged["probe_locked_until"] = lease["probe_locked_until"]
        merged["probe_request_id"] = lease.get("probe_request_id")
        merged["probe_last_activity_at"] = lease.get("probe_last_activity_at")
        merged["probe_attempted_at"] = lease["probe_attempted_at"]
        merged["healthy_streak"] = min(canonical["healthy_streak"], alias["healthy_streak"])
    merged["key"] = key
    merged["model"], merged["transport"] = parse_pair_key(key)
    return merged


def migrate_alias_records(data: LedgerDict) -> bool:
    """Normalize a transaction's snapshot; caller owns the exclusive ledger lock."""
    records = data["records"]
    aliases = [key for key in records if key.split("|", 1)[1].endswith("-bridge-http")]
    for alias in aliases:
        key = alias.removesuffix("-bridge-http")
        records[key] = merge_alias_record(key, records.get(key), records.pop(alias))
    return bool(aliases)
