"""Публичный API quarantine-machine v2 (CD-004)."""

from __future__ import annotations

from .config import QuarantineConfig
from .context import EngineContext
from .hard_exclude import StaticLayer, is_hard_excluded, load_static_layer
from .housekeeping import gc
from .ledger import Ledger, LedgerError
from .migration import MigrationOptions, migrate_v1_to_v2
from .models import (
    ClearResult,
    Decision,
    Event,
    LedgerDict,
    ProbeGrant,
    RecordDict,
    is_valid_ts,
    parse_pair_key,
)
from .preflight import decide
from .probe import acquire_probe
from .state_machine import clear, record_event
from .tick import tick

__all__ = [
    "ClearResult",
    "Decision",
    "EngineContext",
    "Event",
    "Ledger",
    "LedgerDict",
    "LedgerError",
    "MigrationOptions",
    "ProbeGrant",
    "QuarantineConfig",
    "RecordDict",
    "StaticLayer",
    "acquire_probe",
    "clear",
    "decide",
    "gc",
    "is_hard_excluded",
    "is_valid_ts",
    "load_static_layer",
    "migrate_v1_to_v2",
    "parse_pair_key",
    "record_event",
    "tick",
]
