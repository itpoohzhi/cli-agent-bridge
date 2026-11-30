"""Контекст исполнения движка quarantine-machine (CD-004)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import QuarantineConfig


@dataclass(frozen=True)
class EngineContext:
    """Явные зависимости и пути рантайма без глобального состояния."""

    cfg: QuarantineConfig
    state_dir: Path
    hard_exclude_path: Path
    model_notes_path: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "state_dir", Path(self.state_dir))
        object.__setattr__(self, "hard_exclude_path", Path(self.hard_exclude_path))
        if self.model_notes_path is not None:
            object.__setattr__(self, "model_notes_path", Path(self.model_notes_path))
