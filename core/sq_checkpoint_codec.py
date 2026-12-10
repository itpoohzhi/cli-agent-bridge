"""Strict SQ checkpoint schema validation and bounded v1-to-v2 migration."""

import json
import math
from dataclasses import asdict, dataclass, field, replace
from typing import cast

from core.sq_types import ConfigSnapshot, HealthState, Outcome, OutcomeSample, PairKey
from core.sq_window import WindowState, prune_window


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


@dataclass(frozen=True, slots=True)
class CheckpointEnvelope:
    """Снимок одной загрузки; версия схемы задаётся именованным аргументом."""

    boot_id: str
    epoch: int
    saved_at_s: float
    records: tuple[CheckpointEntry, ...]
    schema_version: int = field(default=2, kw_only=True)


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


def _entry(value: object, schema: int, config: ConfigSnapshot) -> CheckpointEntry:
    """Validate the exact versioned field set before converting any values."""
    added = {"samples", "window_incomplete_until_s", "recovery_generation"}
    fields = set(CheckpointEntry.__dataclass_fields__)
    data = _mapping(value, fields - added if schema == 1 else fields)
    pair = _mapping(data["pair"], {"model_id", "transport_id"})
    samples: list[OutcomeSample] = []
    if schema == 2:
        raw = data["samples"]
        if not isinstance(raw, (list, tuple)) or len(raw) > config.checkpoint_max_bytes:
            raise CheckpointCorruptError("Invalid sample list")
        for item in raw:
            sample = _mapping(item, {"at_s", "outcome"})
            samples.append(
                OutcomeSample(
                    _number(sample["at_s"]),
                    Outcome(_string(sample["outcome"])),
                )
            )
    return CheckpointEntry(
        pair=PairKey(_string(pair["model_id"]), _string(pair["transport_id"])),
        state=HealthState(_string(data["state"])),
        consecutive_failures=_integer(data["consecutive_failures"]),
        quarantine_until_s=_number(data["quarantine_until_s"]),
        last_probe_at_s=_number(data["last_probe_at_s"]),
        epoch=_integer(data["epoch"]),
        version=_integer(data["version"]),
        samples=tuple(samples),
        window_incomplete_until_s=_number(data["window_incomplete_until_s"])
        if schema == 2
        else 0.0,
        recovery_generation=_integer(data["recovery_generation"]) if schema == 2 else 0,
    )


def validate_envelope(
    value: object,
    config: ConfigSnapshot,
    now_s: float | None = None,
) -> CheckpointEnvelope:
    """Migrate v1, reject corrupt records, and prune only at explicit restore time."""
    data = _mapping(value, set(CheckpointEnvelope.__dataclass_fields__))
    schema = _integer(data["schema_version"])
    if schema not in (1, 2):
        raise CheckpointCorruptError("Unknown checkpoint schema")
    raw = data["records"]
    if not isinstance(raw, (list, tuple)) or len(raw) > config.max_pairs:
        raise CheckpointCorruptError("Invalid record list")
    records = tuple(_entry(item, schema, config) for item in raw)
    epoch = _integer(data["epoch"])
    saved_at = _number(data["saved_at_s"])
    if len({r.pair for r in records}) != len(records):
        raise CheckpointCorruptError("Duplicate pair")
    if any(r.epoch != epoch for r in records):
        raise CheckpointCorruptError("Inconsistent record epochs")
    if any(sample.at_s > saved_at for r in records for sample in r.samples):
        raise CheckpointCorruptError("Sample newer than checkpoint")
    if now_s is not None:
        at_s = _number(now_s)
        restored: list[CheckpointEntry] = []
        for record in records:
            window = prune_window(
                WindowState(
                    record.samples,
                    record.consecutive_failures,
                    record.window_incomplete_until_s,
                ),
                at_s,
                config,
            )
            restored.append(
                replace(
                    record,
                    samples=window.samples,
                    window_incomplete_until_s=window.window_incomplete_until_s,
                )
            )
        records = tuple(restored)
    elif any(len(r.samples) > config.max_window_samples for r in records):
        raise CheckpointCorruptError("Sample capacity exceeded")
    return CheckpointEnvelope(
        boot_id=_string(data["boot_id"]),
        epoch=epoch,
        saved_at_s=saved_at,
        records=records,
    )


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate JSON keys rather than silently accepting substitutions."""
    result = dict(items)
    if len(result) != len(items):
        raise CheckpointCorruptError("Duplicate JSON key")
    return result


def decode_checkpoint(
    payload: bytes,
    config: ConfigSnapshot,
    now_s: float,
) -> CheckpointEnvelope:
    """Bound bytes before parsing, then strictly validate and restore the window."""
    if len(payload) > config.checkpoint_max_bytes:
        raise CheckpointCorruptError("Checkpoint byte capacity exceeded")
    return validate_envelope(
        json.loads(payload, object_pairs_hook=_unique_object),
        config,
        now_s,
    )


def encode_checkpoint(envelope: CheckpointEnvelope, config: ConfigSnapshot) -> bytes:
    """Emit v2 only; validate even programmatically constructed dataclasses."""
    validated = validate_envelope(asdict(envelope), config)
    payload = json.dumps(asdict(validated), ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )
    if len(payload) > config.checkpoint_max_bytes:
        raise CheckpointCorruptError("Checkpoint byte capacity exceeded")
    return payload
