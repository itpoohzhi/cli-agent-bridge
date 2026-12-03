"""SSOT-конфигурация карантинной машины (AD-006, CD-002)."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import cast

VALID_MODES: frozenset[str] = frozenset({"enforcing", "shadow"})
REQUIRED_ESCALATION_MAX: int = 6


@dataclass(frozen=True)
class QuarantineConfig:
    """Единственный источник числовых порогов, таймаутов и режима работы."""

    STORM_N: int = 3
    STORM_WINDOW_SECONDS: int = 300
    SPARSE_M: int = 6
    SPARSE_WINDOW_SECONDS: int = 3600
    LANDING_DELAY_SECONDS: int = 600
    BACKOFF_BASE_SECONDS: int = 1800
    BACKOFF_CAP_SECONDS: int = 86400
    ESCALATION_MAX: int = REQUIRED_ESCALATION_MAX
    PROBE_LOCK_SECONDS: int = 300
    PROBE_RETRY_AFTER_FLOOR_SECONDS: int = 60
    PROBE_IDLE_FAIL_OPEN: bool = True
    MAX_PROBE_ATTEMPTS: int = 3
    MAX_PROBE_EXTENSIONS: int = 2
    PROBE_WINDOW_SECONDS: int = 3600
    HEALTHY_STREAK_REQUIRED: int = 2
    QUOTA_RESET_MIN_SECONDS: int = PROBE_RETRY_AFTER_FLOOR_SECONDS
    QUOTA_RESET_MAX_SECONDS: int = 86400
    GC_THRESHOLD_SECONDS: int = 86400
    LEGACY_TTL_SECONDS: int = 86400
    TICK_STALE_SECONDS: int = 300
    MODE: str = "enforcing"

    def __post_init__(self) -> None:
        self._validate_numeric_fields()
        self._validate_invariants()

    def _validate_numeric_fields(self) -> None:
        for field in fields(self):
            value = cast(object, object.__getattribute__(self, field.name))
            if field.name == "PROBE_IDLE_FAIL_OPEN":
                if type(value) is not bool:
                    raise ValueError("PROBE_IDLE_FAIL_OPEN must be a boolean")
            elif field.name != "MODE" and (
                isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0
            ):
                raise ValueError(f"{field.name} must be a positive number")

    def _validate_invariants(self) -> None:
        if self.ESCALATION_MAX != REQUIRED_ESCALATION_MAX:
            raise ValueError(f"ESCALATION_MAX must be {REQUIRED_ESCALATION_MAX}")
        if self.MODE not in VALID_MODES:
            raise ValueError(f"MODE must be one of {sorted(VALID_MODES)}")
        if self.QUOTA_RESET_MIN_SECONDS > self.QUOTA_RESET_MAX_SECONDS:
            raise ValueError("QUOTA_RESET_MIN_SECONDS exceeds QUOTA_RESET_MAX_SECONDS")
        if self.BACKOFF_BASE_SECONDS > self.BACKOFF_CAP_SECONDS:
            raise ValueError("BACKOFF_BASE_SECONDS exceeds BACKOFF_CAP_SECONDS")
