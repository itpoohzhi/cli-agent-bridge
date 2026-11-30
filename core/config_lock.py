from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from core.wave2_flags import FLAG_CONFIG_LOCK_MODE, resolved_mode


@dataclass(frozen=True, slots=True)
class LockReport:
    status: str
    reason: str = ""
    drifted: bool = False

    @classmethod
    def skipped(cls) -> LockReport:
        return cls(status="skipped")


def startup(
    fleet_path: Path, lock_path: Path, providers_dir: Path, mode: str | None = None
) -> LockReport:
    eff_mode = resolved_mode(FLAG_CONFIG_LOCK_MODE) if mode is None else mode
    if eff_mode == "off":
        return LockReport.skipped()
    return LockReport(status="ok")
