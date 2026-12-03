"""Чистая нормализация `--effort` для Claude Code CLI (без побочных эффектов и I/O)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

CLAUDE_CLI_EFFORT_LEVELS: Final[tuple[str, ...]] = ("low", "medium", "high", "xhigh", "max")
SUPPORTED_CLAUDE_DEFAULT_EFFORTS: Final[dict[str, str]] = {
    "claude-opus-5-5": "high",
    "claude-sonnet-5-5": "high",
    "claude-haiku-5-5": "low",
}
_FALLBACK_MODEL: Final[str] = "claude-sonnet-5-5"
_HAIKU: Final[str] = "claude-haiku-5-5"
_SONNET: Final[str] = "claude-sonnet-5-5"
_LEVELS_BY_MODEL: Final[dict[str, tuple[str, ...]]] = {
    _HAIKU: CLAUDE_CLI_EFFORT_LEVELS,
    _SONNET: CLAUDE_CLI_EFFORT_LEVELS[:4],
}
_OPUS_LEVELS: Final[tuple[str, ...]] = CLAUDE_CLI_EFFORT_LEVELS[:3]


def normalize_claude_cli_effort(
    value: object,
    model: str = _FALLBACK_MODEL,
    default_map: Mapping[str, str] | None = None,
) -> str:
    """Приводит effort к допустимому уровню модели; `off`/`none`/пусто/неизвестное -> default модели.

    Никогда не возвращает `off`/`none`: Claude CLI такого уровня не принимает.
    """
    eff = str(value or "").strip().lower()
    defaults = SUPPORTED_CLAUDE_DEFAULT_EFFORTS if default_map is None else default_map
    default = defaults.get(model, "high")
    if model == _SONNET and eff == "max":
        return "xhigh"
    if model not in _LEVELS_BY_MODEL and eff in ("xhigh", "max"):
        return "high"
    levels = _LEVELS_BY_MODEL.get(model, _OPUS_LEVELS)
    return eff if eff in levels else default
