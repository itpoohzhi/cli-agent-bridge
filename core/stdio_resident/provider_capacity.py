"""Thread-safe provider capacity declarations and slot pool management."""

from __future__ import annotations

import importlib
import json
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "ProviderCapacityPool",
    "ProviderCapacitySpec",
    "claim_slot",
    "open_pool",
    "read_provider_capacity",
    "read_provider_capacity_specs",
    "release_slot",
]


def _validate_provider_id(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(
            f"Invalid provider_id {value!r}: must be a non-empty string without leading or trailing whitespace"
        )
    return value


def _validate_slot_count(value: object, *, field_name: str, provider_id: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(
            f"Invalid {field_name} for provider {provider_id!r}: expected non-negative integer, got {value!r}"
        )
    return value


def _load_document(raw_text: str) -> object:
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError:
        pass

    try:
        yaml_mod = importlib.import_module("yaml")
    except ImportError as exc:
        raise ValueError(
            "PyYAML is required for non-JSON provider capacity declarations"
        ) from exc

    safe_load = getattr(yaml_mod, "safe_load", None)
    if not callable(safe_load):
        raise ValueError("PyYAML is required for non-JSON provider capacity declarations")

    yaml_error_cls = getattr(yaml_mod, "YAMLError", Exception)
    if not (isinstance(yaml_error_cls, type) and issubclass(yaml_error_cls, BaseException)):
        yaml_error_cls = Exception

    try:
        return safe_load(raw_text)
    except yaml_error_cls as exc:
        raise ValueError(f"Failed to parse YAML provider capacity declaration: {exc}") from exc


def _extract_provider_slots(provider_id: str, entry: object) -> int:
    if isinstance(entry, int) and not isinstance(entry, bool):
        return _validate_slot_count(entry, field_name="free_slots", provider_id=provider_id)

    if not isinstance(entry, Mapping):
        raise ValueError(
            f"Invalid capacity entry for provider {provider_id!r}: expected mapping or non-negative integer"
        )

    found: dict[str, int] = {}

    if "free_slots" in entry:
        found["free_slots"] = _validate_slot_count(
            entry["free_slots"],
            field_name="free_slots",
            provider_id=provider_id,
        )

    if "limits" in entry:
        limits_obj = entry["limits"]
        if not isinstance(limits_obj, Mapping):
            raise ValueError(
                f"Invalid limits section for provider {provider_id!r}: expected mapping"
            )
        if "max_concurrent" in limits_obj:
            found["limits.max_concurrent"] = _validate_slot_count(
                limits_obj["max_concurrent"],
                field_name="limits.max_concurrent",
                provider_id=provider_id,
            )

    if "max_concurrent" in entry:
        found["max_concurrent"] = _validate_slot_count(
            entry["max_concurrent"],
            field_name="max_concurrent",
            provider_id=provider_id,
        )

    if not found:
        raise ValueError(
            f"Provider {provider_id!r} declaration missing slot count "
            "(expected free_slots, limits.max_concurrent, or max_concurrent)"
        )

    distinct_values = set(found.values())
    if len(distinct_values) > 1:
        raise ValueError(
            f"Conflicting slot declarations for provider {provider_id!r}: {found}"
        )

    return next(iter(distinct_values))


@dataclass(frozen=True)
class ProviderCapacitySpec:
    """Validated capacity declaration for a single provider."""

    provider_id: str
    free_slots: int

    def __post_init__(self) -> None:
        _validate_provider_id(self.provider_id)
        _validate_slot_count(
            self.free_slots,
            field_name="free_slots",
            provider_id=self.provider_id,
        )


def read_provider_capacity_specs(path: Path | str) -> dict[str, ProviderCapacitySpec]:
    """Read and validate provider capacity declarations from a JSON or YAML file."""
    file_path = Path(path)
    raw_text = file_path.read_text(encoding="utf-8")
    doc = _load_document(raw_text)

    if not isinstance(doc, Mapping):
        raise ValueError("Provider capacity declaration document must be a mapping")

    specs: dict[str, ProviderCapacitySpec] = {}

    if "providers" in doc:
        providers_section = doc["providers"]
        if isinstance(providers_section, Mapping):
            for raw_pid, entry in providers_section.items():
                pid = _validate_provider_id(raw_pid)
                slots = _extract_provider_slots(pid, entry)
                specs[pid] = ProviderCapacitySpec(provider_id=pid, free_slots=slots)
        elif isinstance(providers_section, list):
            for item in providers_section:
                if not isinstance(item, Mapping):
                    raise ValueError("Each provider entry in 'providers' list must be a mapping")
                raw_pid = item.get("provider_id", item.get("id"))
                pid = _validate_provider_id(raw_pid)
                if pid in specs:
                    raise ValueError(f"Duplicate provider_id in declaration: {pid!r}")
                slots = _extract_provider_slots(pid, item)
                specs[pid] = ProviderCapacitySpec(provider_id=pid, free_slots=slots)
        else:
            raise ValueError("'providers' field must be a mapping or a list of mappings")
        return specs

    if "provider_id" in doc or "id" in doc:
        raw_pid = doc.get("provider_id", doc.get("id"))
        pid = _validate_provider_id(raw_pid)
        slots = _extract_provider_slots(pid, doc)
        specs[pid] = ProviderCapacitySpec(provider_id=pid, free_slots=slots)
        return specs

    for raw_pid, entry in doc.items():
        pid = _validate_provider_id(raw_pid)
        slots = _extract_provider_slots(pid, entry)
        specs[pid] = ProviderCapacitySpec(provider_id=pid, free_slots=slots)

    return specs


def read_provider_capacity(declaration_path: Path | str) -> dict[str, int]:
    """Read and validate declared provider free slot counts from a JSON or YAML file."""
    return {
        pid: spec.free_slots
        for pid, spec in read_provider_capacity_specs(declaration_path).items()
    }


class ProviderCapacityPool:
    """Thread-safe in-memory slot pool tracking free slots per provider."""

    def __init__(
        self,
        capacities: Mapping[str, int | ProviderCapacitySpec] | Iterable[ProviderCapacitySpec],
    ) -> None:
        self._lock = threading.Lock()
        initial: dict[str, int] = {}

        if isinstance(capacities, Mapping):
            for raw_pid, raw_val in capacities.items():
                pid = _validate_provider_id(raw_pid)
                if isinstance(raw_val, ProviderCapacitySpec):
                    if raw_val.provider_id != pid:
                        raise ValueError(
                            f"Mismatched provider_id: key {pid!r} != spec {raw_val.provider_id!r}"
                        )
                    slots = raw_val.free_slots
                else:
                    slots = _validate_slot_count(
                        raw_val,
                        field_name="free_slots",
                        provider_id=pid,
                    )
                initial[pid] = slots
        else:
            for spec in capacities:
                if not isinstance(spec, ProviderCapacitySpec):
                    raise ValueError(
                        f"Expected ProviderCapacitySpec instance, got {type(spec).__name__}"
                    )
                if spec.provider_id in initial:
                    raise ValueError(f"Duplicate provider_id in pool: {spec.provider_id!r}")
                initial[spec.provider_id] = spec.free_slots

        self._initial_slots: dict[str, int] = dict(initial)
        self._free_slots: dict[str, int] = dict(initial)

    @property
    def providers(self) -> tuple[str, ...]:
        """Return tuple of registered provider IDs."""
        with self._lock:
            return tuple(self._free_slots.keys())

    def free_slots(self, provider_id: str) -> int:
        """Return current free slot count for a single provider."""
        pid = _validate_provider_id(provider_id)
        with self._lock:
            if pid not in self._free_slots:
                raise KeyError(f"Unknown provider_id: {pid!r}")
            return self._free_slots[pid]

    def snapshot_free_slots(self) -> dict[str, int]:
        """Return an atomic point-in-time copy of free slots for all providers."""
        with self._lock:
            return dict(self._free_slots)

    def claim(self, provider_id: str) -> bool:
        """Atomically claim one slot for provider_id; return False if exhausted."""
        pid = _validate_provider_id(provider_id)
        with self._lock:
            if pid not in self._free_slots:
                raise KeyError(f"Unknown provider_id: {pid!r}")
            if self._free_slots[pid] <= 0:
                return False
            self._free_slots[pid] -= 1
            return True

    def release(self, provider_id: str) -> None:
        """Atomically release one previously claimed slot for provider_id."""
        pid = _validate_provider_id(provider_id)
        with self._lock:
            if pid not in self._free_slots:
                raise KeyError(f"Unknown provider_id: {pid!r}")
            if self._free_slots[pid] >= self._initial_slots[pid]:
                raise ValueError(
                    f"Cannot release slot for provider {pid!r}: already at full capacity "
                    f"({self._initial_slots[pid]})"
                )
            self._free_slots[pid] += 1


def open_pool(
    source: Path
    | str
    | Mapping[str, int | ProviderCapacitySpec]
    | Iterable[ProviderCapacitySpec],
) -> ProviderCapacityPool:
    """Create a ProviderCapacityPool from a declaration file path or validated capacities."""
    if isinstance(source, (Path, str)):
        specs = read_provider_capacity(source)
        return ProviderCapacityPool(specs)
    return ProviderCapacityPool(source)


def claim_slot(pool: ProviderCapacityPool, provider_id: str) -> bool:
    """Claim one slot from pool for provider_id."""
    return pool.claim(provider_id)


def release_slot(pool: ProviderCapacityPool, provider_id: str) -> None:
    """Release one slot back to pool for provider_id."""
    pool.release(provider_id)
