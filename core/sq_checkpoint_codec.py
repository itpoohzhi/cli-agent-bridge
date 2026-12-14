"""Strict SQ checkpoint schema validation, v1/v2-to-v3 migration, and v2 rollback."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field, replace
from typing import cast

from core.sq_types import ConfigSnapshot, HealthState, Outcome, OutcomeSample, PairKey
from core.sq_window import WindowState, prune_window

_V2_ADDED = {"samples", "window_incomplete_until_s", "recovery_generation"}
_V3_ADDED = {"quarantine_started_at_s"}

class CheckpointCorruptError(ValueError):
    """Снимок повреждён либо его путь небезопасен."""

@dataclass(frozen=True, slots=True)
class CheckpointEntry:
    """Долговечные поля здоровья одной пары."""

    pair: PairKey
    state: HealthState
    consecutive_failures: int
    quarantine_until_s: float
    last_probe_at_s: float
    epoch: int
    version: int
    samples: tuple[OutcomeSample, ...] = ()
    window_incomplete_until_s: float = 0.0
    recovery_generation: int = 0
    quarantine_started_at_s: float = 0.0

@dataclass(frozen=True, slots=True)
class CheckpointEnvelope:
    """Снимок одной загрузки; версия схемы задаётся именованным аргументом."""

    boot_id: str
    epoch: int
    saved_at_s: float
    records: tuple[CheckpointEntry, ...]
    schema_version: int = field(default=3, kw_only=True)

def _mapping(value: object, fields: set[str]) -> dict[str, object]:
    """Принимает только объект с точным набором полей схемы."""
    if not isinstance(value, dict) or set(value) != fields:
        raise CheckpointCorruptError("Неверные поля снимка")
    return cast(dict[str, object], value)

def _integer(value: object) -> int:
    """Проверяет неотрицательное целое без преобразования булевых значений."""
    if type(value) is not int or value < 0:
        raise CheckpointCorruptError("Требуется неотрицательное целое")
    return value

def _number(value: object) -> float:
    """Проверяет конечное неотрицательное время."""
    if type(value) not in (int, float):
        raise CheckpointCorruptError("Требуется числовое время")
    result = float(cast(float, value))
    if not math.isfinite(result) or result < 0:
        raise CheckpointCorruptError("Недопустимое время")
    return result

def _string(value: object) -> str:
    """Проверяет непустой идентификатор."""
    if not isinstance(value, str) or not value.strip():
        raise CheckpointCorruptError("Требуется непустая строка")
    return value

def _entry_fields(schema: int) -> set[str]:
    """Return the exact field set required for a checkpoint entry schema."""
    fields = set(CheckpointEntry.__dataclass_fields__)
    if schema == 1:
        return fields - _V2_ADDED - _V3_ADDED
    return fields - _V3_ADDED if schema == 2 else fields

def _parse_samples(raw: object, config: ConfigSnapshot) -> tuple[OutcomeSample, ...]:
    """Validate and decode bounded outcome samples for v2+ entries."""
    if not isinstance(raw, (list, tuple)) or len(raw) > config.checkpoint_max_bytes:
        raise CheckpointCorruptError("Invalid sample list")
    out: list[OutcomeSample] = []
    for item in raw:
        s = _mapping(item, {"at_s", "outcome"})
        out.append(OutcomeSample(_number(s["at_s"]), Outcome(_string(s["outcome"]))))
    return tuple(out)

def _entry(value: object, schema: int, config: ConfigSnapshot) -> CheckpointEntry:
    """Validate the exact versioned field set before converting any values."""
    data = _mapping(value, _entry_fields(schema))
    pair = _mapping(data["pair"], {"model_id", "transport_id"})
    v2 = schema >= 2
    return CheckpointEntry(
        PairKey(_string(pair["model_id"]), _string(pair["transport_id"])),
        HealthState(_string(data["state"])),
        _integer(data["consecutive_failures"]),
        _number(data["quarantine_until_s"]),
        _number(data["last_probe_at_s"]),
        _integer(data["epoch"]),
        _integer(data["version"]),
        _parse_samples(data["samples"], config) if v2 else (),
        _number(data["window_incomplete_until_s"]) if v2 else 0.0,
        _integer(data["recovery_generation"]) if v2 else 0,
        _number(data["quarantine_started_at_s"]) if schema == 3 else 0.0,
    )

def _norm_quarantine(
    entry: CheckpointEntry,
    schema: int,
    saved_at_s: float,
    config: ConfigSnapshot,
) -> CheckpointEntry:
    """Enforce quarantine_started_at_s and quarantine_ceiling_s invariants."""
    if entry.state is HealthState.LIVE:
        return replace(entry, quarantine_started_at_s=0.0, quarantine_until_s=0.0)
    raw_started = entry.quarantine_started_at_s
    if raw_started > saved_at_s:
        raise CheckpointCorruptError("Quarantine start newer than checkpoint")
    until_s = entry.quarantine_until_s
    if saved_at_s == 0.0:
        return replace(
            entry,
            quarantine_started_at_s=0.0,
            quarantine_until_s=min(until_s, config.quarantine_ceiling_s),
        )
    if schema in (1, 2):
        ttl = config.quarantine_ttl_s
        inferred = min(saved_at_s, until_s - ttl) if until_s > ttl else saved_at_s
        started = max(0.0, min(saved_at_s, inferred))
    else:
        started = raw_started
    bounded = min(until_s, started + config.quarantine_ceiling_s)
    return replace(entry, quarantine_started_at_s=started, quarantine_until_s=bounded)

def _validate_records(
    records: tuple[CheckpointEntry, ...], epoch: int, saved_at_s: float
) -> None:
    """Reject duplicate pairs, mismatched epochs, and samples after saved_at_s."""
    if len({r.pair for r in records}) != len(records):
        raise CheckpointCorruptError("Duplicate pair")
    if any(r.epoch != epoch for r in records):
        raise CheckpointCorruptError("Inconsistent record epochs")
    if any(sample.at_s > saved_at_s for r in records for sample in r.samples):
        raise CheckpointCorruptError("Sample newer than checkpoint")

def _restore_records(
    records: tuple[CheckpointEntry, ...],
    schema: int,
    saved_at_s: float,
    config: ConfigSnapshot,
    at_s: float | None,
) -> tuple[CheckpointEntry, ...]:
    """Normalize quarantine invariants and prune windows when restoring at now_s."""
    if at_s is None:
        if any(len(r.samples) > config.max_window_samples for r in records):
            raise CheckpointCorruptError("Sample capacity exceeded")
        return tuple(
            _norm_quarantine(r, schema, saved_at_s, config) for r in records
        )
    restored: list[CheckpointEntry] = []
    for rec in records:
        norm = _norm_quarantine(rec, schema, saved_at_s, config)
        ws = WindowState(
            norm.samples, norm.consecutive_failures, norm.window_incomplete_until_s
        )
        win = prune_window(ws, at_s, config)
        restored.append(
            replace(
                norm,
                samples=win.samples,
                window_incomplete_until_s=win.window_incomplete_until_s,
            )
        )
    return tuple(restored)

def validate_envelope(
    value: object, config: ConfigSnapshot, now_s: float | None = None
) -> CheckpointEnvelope:
    """Migrate v1/v2 to v3, reject corrupt records, and normalize invariants."""
    data = _mapping(value, set(CheckpointEnvelope.__dataclass_fields__))
    schema = _integer(data["schema_version"])
    if schema not in (1, 2, 3):
        raise CheckpointCorruptError("Unknown checkpoint schema")
    raw = data["records"]
    if not isinstance(raw, (list, tuple)) or len(raw) > config.max_pairs:
        raise CheckpointCorruptError("Invalid record list")
    records = tuple(_entry(item, schema, config) for item in raw)
    epoch = _integer(data["epoch"])
    saved_at = _number(data["saved_at_s"])
    _validate_records(records, epoch, saved_at)
    at_s = _number(now_s) if now_s is not None else None
    normalized = _restore_records(records, schema, saved_at, config, at_s)
    return CheckpointEnvelope(
        _string(data["boot_id"]), epoch, saved_at, normalized
    )

def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate JSON keys rather than silently accepting substitutions."""
    result = dict(items)
    if len(result) != len(items):
        raise CheckpointCorruptError("Duplicate JSON key")
    return result

def decode_checkpoint(
    payload: bytes, config: ConfigSnapshot, now_s: float
) -> CheckpointEnvelope:
    """Bound bytes before parsing, then strictly validate and restore the window."""
    if len(payload) > config.checkpoint_max_bytes:
        raise CheckpointCorruptError("Checkpoint byte capacity exceeded")
    raw = json.loads(payload, object_pairs_hook=_unique_object)
    return validate_envelope(raw, config, now_s)

def _filter_record(rec: object, allowed: set[str]) -> object:
    """Keep only fields belonging to the target schema version."""
    if not isinstance(rec, dict):
        return rec
    return {k: v for k, v in cast(dict[str, object], rec).items() if k in allowed}

def _validate_for_encode(
    envelope: CheckpointEnvelope, config: ConfigSnapshot
) -> CheckpointEnvelope:
    """Validate and migrate an envelope prior to serialization."""
    schema = _integer(envelope.schema_version)
    if schema not in (1, 2, 3):
        raise CheckpointCorruptError("Unknown checkpoint schema")
    payload: dict[str, object] = asdict(envelope)
    if schema in (1, 2) and isinstance(payload["records"], (list, tuple)):
        allowed = _entry_fields(schema)
        items = cast(list[object] | tuple[object, ...], payload["records"])
        payload["records"] = [_filter_record(rec, allowed) for rec in items]
    return validate_envelope(payload, config)

def encode_checkpoint(envelope: CheckpointEnvelope, config: ConfigSnapshot) -> bytes:
    """Emit v3 only; validate even programmatically constructed dataclasses."""
    validated = _validate_for_encode(envelope, config)
    raw = json.dumps(asdict(validated), ensure_ascii=False, allow_nan=False)
    payload = raw.encode("utf-8")
    if len(payload) > config.checkpoint_max_bytes:
        raise CheckpointCorruptError("Checkpoint byte capacity exceeded")
    return payload

def _entry_to_v2_dict(entry: CheckpointEntry) -> dict[str, object]:
    """Serialize one CheckpointEntry into the strict 10-field v2 representation."""
    samples = [
        {"at_s": _number(s.at_s), "outcome": s.outcome.value}
        for s in entry.samples
        if s.outcome is not Outcome.FAIL_TERMINAL
    ]
    return {
        "pair": {
            "model_id": _string(entry.pair.model_id),
            "transport_id": _string(entry.pair.transport_id),
        },
        "state": entry.state.value,
        "consecutive_failures": _integer(entry.consecutive_failures),
        "quarantine_until_s": _number(entry.quarantine_until_s),
        "last_probe_at_s": _number(entry.last_probe_at_s),
        "epoch": _integer(entry.epoch),
        "version": _integer(entry.version),
        "samples": samples,
        "window_incomplete_until_s": _number(entry.window_incomplete_until_s),
        "recovery_generation": _integer(entry.recovery_generation),
    }

def export_checkpoint_v2(
    envelope: CheckpointEnvelope, config: ConfigSnapshot | None = None
) -> bytes:
    """Serialize a CheckpointEnvelope into strict v2 JSON bytes for rollback."""
    if _integer(envelope.schema_version) not in (1, 2, 3):
        raise CheckpointCorruptError("Unknown checkpoint schema")
    source = _validate_for_encode(envelope, config) if config is not None else envelope
    v2_body: dict[str, object] = {
        "schema_version": 2,
        "boot_id": _string(source.boot_id),
        "epoch": _integer(source.epoch),
        "saved_at_s": _number(source.saved_at_s),
        "records": [_entry_to_v2_dict(entry) for entry in source.records],
    }
    payload = json.dumps(v2_body, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if config is not None and len(payload) > config.checkpoint_max_bytes:
        raise CheckpointCorruptError("Checkpoint byte capacity exceeded")
    return payload
