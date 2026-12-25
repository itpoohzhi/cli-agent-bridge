from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json

from core.agy_conversation_store import PromptCheckpoint
from core.session_continuity import canonical_digest

MAX_ECHO_CHARS = 32_768


@dataclass(frozen=True, slots=True)
class TurnShape:
    """Параметры хода, влияющие на совместимость сессии при возобновлении."""

    model: str
    effort: str
    cwd: str
    emulate_tools: bool
    tools: object


@dataclass(frozen=True, slots=True)
class DeltaDecision:
    """Результат проверки префикса и извлечения дельты промпта."""

    delta: str
    reason: str


def shape_fingerprint(shape: TurnShape) -> str:
    """Вычисляет детерминированный отпечаток конфигурации хода."""
    payload: dict[str, object] = {
        "model": shape.model,
        "effort": shape.effort,
        "cwd": shape.cwd,
        "emulate_tools": shape.emulate_tools,
        "tools": shape.tools,
    }
    serialized = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return canonical_digest([], scope=serialized)


def _prefix_digest(prefix: str, fingerprint: str) -> str:
    """Вычисляет дайджест префикса промпта в контексте отпечатка хода."""
    return canonical_digest(
        [{"role": "prompt", "content": prefix}],
        scope=fingerprint,
    )


def build_echo(text: str, tool_names: Sequence[str]) -> tuple[str, ...]:
    """Формирует упорядоченные маркеры эха ответа и вызовов инструментов."""
    items: list[str] = []
    cleaned = text.strip()
    if cleaned and len(cleaned) <= MAX_ECHO_CHARS:
        items.append(cleaned)
    for name in tool_names:
        cleaned_name = name.strip()
        if cleaned_name:
            items.append(cleaned_name)
    return tuple(items)


def make_checkpoint(
    prompt: str,
    fingerprint: str,
    echo: tuple[str, ...],
) -> PromptCheckpoint:
    """Создаёт контрольную точку префикса промпта для последующего сравнения."""
    return PromptCheckpoint(
        length=len(prompt),
        digest=_prefix_digest(prompt, fingerprint),
        echo=tuple(echo),
    )


def _echo_in_order(tail: str, echo: tuple[str, ...]) -> bool:
    """Проверяет последовательное присутствие маркеров эха в хвосте промпта."""
    pos = 0
    for item in echo:
        idx = tail.find(item, pos)
        if idx < 0:
            return False
        pos = idx + len(item)
    return True


def select_delta(
    prompt: str,
    fingerprint: str,
    checkpoint: PromptCheckpoint,
) -> DeltaDecision:
    """Проверяет неизменность префикса и возвращает дельту промпта."""
    prefix_len = checkpoint.length
    if len(prompt) < prefix_len:
        return DeltaDecision("", "prompt_rewritten")
    if _prefix_digest(prompt[:prefix_len], fingerprint) != checkpoint.digest:
        return DeltaDecision("", "prompt_rewritten")
    tail = prompt[prefix_len:]
    if not tail.strip():
        return DeltaDecision("", "empty_delta")
    if not _echo_in_order(tail, checkpoint.echo):
        return DeltaDecision("", "echo_mismatch")
    return DeltaDecision(tail, "resumed")
