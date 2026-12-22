"""Чистые сканеры префиксов tool-тегов и конвертов живого стрима (LIVE-INVOKE-001).

Без окружения, без I/O: работают над буфером/литералами; вызываются StreamNormalizer.
"""

from __future__ import annotations

from collections.abc import Sequence

from core.tool_mode import rejected_envelope_prefix_len

# Конверты, которые invoke-нормализация `ToolCallParser` разбирает в tool_calls;
# antml-формы нормализатор не поддерживает — они остаются fail-closed.
_INVOKE_NORMALIZABLE_STEMS = ("<invoke", "</invoke", "<execute", "</execute")


def invoke_normalizable_envelope(literal: str) -> bool:
    """True — конверт разбираем invoke-нормализацией (не голый antml-остаток)."""
    return literal.lower().startswith(_INVOKE_NORMALIZABLE_STEMS)


def partial_prefix_len(buf: str, literals: Sequence[str]) -> int:
    """Длина хвоста буфера — собственного префикса одного из литералов."""
    best = 0
    for literal in literals:
        limit = min(len(literal) - 1, len(buf))
        for length in range(limit, best, -1):
            if buf[-length:] == literal[:length]:
                best = length
                break
    return best


def has_tool_prefix_candidate(
    text: str,
    candidates: Sequence[tuple[str, str, str]],
    reject_envelopes: bool,
) -> bool:
    """True — удержанный хвост оборван на префиксе тега; голый `</` — не префикс."""
    if len(text) < 2 or text == "</":
        return False
    if any(literal.startswith(text) for literal, _kind, tag in candidates if not tag):
        return True
    return reject_envelopes and rejected_envelope_prefix_len(text) == len(text)
