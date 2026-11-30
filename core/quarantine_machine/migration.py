"""Чистая fail-closed миграция v1 -> v2 без wildcard-ключей (AD-011, BND-005)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backoff import clamp_level
from .config import QuarantineConfig
from .journal import JournalRecord, append_journal
from .ledger import Ledger
from .models import (
    LedgerDict,
    RecordDict,
    is_valid_ts,
    make_default_record,
    parse_pair_key,
    validate_now,
)


@dataclass(frozen=True)
class MigrationOptions:
    transport_map: dict[str, str] | None = None
    default_transport: str | None = None
    allow_drop_active_penalties: bool = False
    cfg: QuarantineConfig = QuarantineConfig()


def _validate_component(value: Any, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or "|" in value
        or "*" in value
    ):
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def _require_nonneg_int(value: Any, label: str, model: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"invalid {label} for {model}")
    return value


def _validate_v1_entry(model: Any, raw: Any) -> tuple[str, int, int, float | None]:
    clean_model = _validate_component(model, "v1 model")
    if not isinstance(raw, dict):
        raise ValueError(f"v1 entry for {clean_model} must be an object")
    fails = _require_nonneg_int(raw.get("fails"), "fails", clean_model)
    trips = _require_nonneg_int(raw.get("penalty_trips", 0), "penalty_trips", clean_model)
    until = raw.get("penalized_until")
    if until is not None and not is_valid_ts(until):
        raise ValueError(f"invalid penalized_until for {clean_model}")
    return clean_model, fails, trips, (float(until) if until is not None else None)


def _load_v1_snapshot(path: Path) -> list[tuple[str, int, int, float | None]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("v1 snapshot root must be an object")
    container = raw["models"] if "models" in raw and isinstance(raw["models"], dict) else raw
    if "models" in raw and not isinstance(raw["models"], dict):
        raise ValueError("v1 snapshot 'models' must be an object")
    return [_validate_v1_entry(m, entry) for m, entry in container.items()]


def _resolve_options(options: MigrationOptions | None, kwargs: dict[str, Any]) -> MigrationOptions:
    allowed = {"transport_map", "default_transport", "allow_drop_active_penalties", "cfg"}
    unknown = set(kwargs) - allowed
    if unknown:
        raise TypeError(f"unexpected keyword arguments: {sorted(unknown)}")
    base = options or MigrationOptions()
    tmap = kwargs.get("transport_map", base.transport_map)
    dtr = kwargs.get("default_transport", base.default_transport)
    if tmap is not None:
        if not isinstance(tmap, dict):
            raise ValueError("transport_map must be a dict")
        for m, tr in tmap.items():
            parse_pair_key(
                f"{_validate_component(m, 'model')}|{_validate_component(tr, 'transport')}"
            )
    if dtr is not None:
        _validate_component(dtr, "default_transport")
    return MigrationOptions(
        transport_map=tmap,
        default_transport=dtr,
        allow_drop_active_penalties=bool(
            kwargs.get("allow_drop_active_penalties", base.allow_drop_active_penalties)
        ),
        cfg=kwargs.get("cfg", base.cfg),
    )


def _build_exact_record(
    entry: tuple[str, int, int, float | None], transport: str, now: float, opts: MigrationOptions
) -> tuple[str, RecordDict, JournalRecord]:
    model, _, trips, until = entry
    key = f"{model}|{transport}"
    rec = make_default_record(key, legacy=False, legacy_fails=None)
    rec["escalation_level"] = clamp_level(trips, opts.cfg)
    rec["last_event_at"] = now
    if until is not None and until > now:
        rec["state"] = "QUARANTINE"
        rec["quarantine_until"] = until
    return key, rec, JournalRecord(now, "migrate", key, "migrated", "EXACT_KEY")


def _build_legacy_record(
    entry: tuple[str, int, int, float | None], active: bool, now: float, opts: MigrationOptions
) -> tuple[str, RecordDict, JournalRecord]:
    model, fails, _, _ = entry
    if active and not opts.allow_drop_active_penalties:
        raise ValueError(f"active penalty for {model!r} without transport mapping")
    key = f"{model}|legacy"
    rec = make_default_record(key, legacy=True, legacy_fails=fails)
    rec["last_event_at"] = now
    reason = "DROPPED_ACTIVE_PENALTY_TO_LEGACY" if active else "HISTORICAL_TO_LEGACY"
    return key, rec, JournalRecord(now, "migrate", key, "migrated", reason, {"fails": fails})


def _plan_records(
    entries: list[tuple[str, int, int, float | None]], now: float, opts: MigrationOptions
) -> tuple[dict[str, RecordDict], list[JournalRecord]]:
    planned: dict[str, RecordDict] = {}
    logs: list[JournalRecord] = []
    for entry in entries:
        model, fails, _, until = entry
        active = until is not None and until > now
        if fails == 0 and not active:
            continue
        transport = (opts.transport_map or {}).get(model) or opts.default_transport
        if transport is not None:
            key, rec, log = _build_exact_record(entry, transport, now, opts)
        else:
            key, rec, log = _build_legacy_record(entry, active, now, opts)
        planned[key] = rec
        logs.append(log)
    return planned, logs


def _merge_planned_tx(data: LedgerDict, planned: dict[str, RecordDict]) -> tuple[bool, set[str]]:
    added_keys: set[str] = set()
    for key, rec in planned.items():
        if key not in data["records"]:
            data["records"][key] = rec
            added_keys.add(key)
    return bool(added_keys), added_keys


def migrate_v1_to_v2(
    v1_snapshot_path: Path,
    v2_ledger_path: Path,
    now: float,
    options: MigrationOptions | None = None,
    **kwargs: Any,
) -> int:
    """Переносит снимок v1 в v2 леджер идемпотентно и строго fail-closed (AD-011)."""
    ts = validate_now(now)
    opts = _resolve_options(options, kwargs)
    entries = _load_v1_snapshot(Path(v1_snapshot_path))
    planned, logs = _plan_records(entries, ts, opts)
    v2_path = Path(v2_ledger_path)
    state_dir = v2_path.parent
    ledger = Ledger(state_dir, ledger_path=v2_path)
    added_keys = ledger.transact(lambda data: _merge_planned_tx(data, planned))
    for entry in logs:
        if entry.key in added_keys:
            append_journal(state_dir, entry)
    return len(added_keys)
