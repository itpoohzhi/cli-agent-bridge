"""Pure, stdlib-only token estimation helpers for cache_control gating (AD-007).

The estimates are heuristics, not exact tokenizer counts.
"""

from __future__ import annotations

import math
from typing import cast

_ASCII_WEIGHT = 0.25
_CYRILLIC_WEIGHT = 0.5
_WIDE_WEIGHT = 1.0
_OTHER_WEIGHT = 0.5

_HAIKU_MIN_TOKENS = 4096
_SONNET_OPUS_MIN_TOKENS = 1024

# Inclusive (start, end) code point ranges counted as one token per character.
_WIDE_RANGES: tuple[tuple[int, int], ...] = (
    (0x1100, 0x11FF),  # Hangul Jamo
    (0x3040, 0x30FF),  # Hiragana / Katakana
    (0x3400, 0x4DBF),  # CJK Extension A
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs
    (0xAC00, 0xD7AF),  # Hangul Syllables
    (0xF900, 0xFAFF),  # CJK Compatibility Ideographs
    (0x20000, 0x2FA1F),  # CJK Extensions B-F and supplement
)


def _char_weight(ch: str) -> float:
    """Return the estimated token weight of a single character."""
    code = ord(ch)
    if code < 0x80:
        return _ASCII_WEIGHT
    if 0x0400 <= code <= 0x04FF:
        return _CYRILLIC_WEIGHT
    for start, end in _WIDE_RANGES:
        if start <= code <= end:
            return _WIDE_WEIGHT
    return _OTHER_WEIGHT


def estimate_tokens(text: str) -> int:
    """Estimate the token count of ``text``.

    Pure ASCII uses ``ceil(len / 4)``; otherwise a weighted per-character
    density is summed and rounded up.
    """
    if not text:
        return 0
    if text.isascii():
        return math.ceil(len(text) / 4)
    return math.ceil(sum(_char_weight(ch) for ch in text))


def _block_text(block: object) -> str:
    """Extract text from a plain string or a ``{"type": "text"}`` block."""
    if isinstance(block, str):
        return block
    if isinstance(block, dict):
        data = cast("dict[str, object]", block)
        text = data.get("text")
        if data.get("type") == "text" and isinstance(text, str):
            return text
    return ""


def content_tokens(content: object) -> int:
    """Estimate tokens for a str or a list of text blocks.

    Non-text blocks and unsupported types contribute nothing.
    """
    if isinstance(content, str):
        return estimate_tokens(content)
    if isinstance(content, list):
        blocks = cast("list[object]", content)
        return estimate_tokens("".join(_block_text(b) for b in blocks))
    return 0


def min_cache_tokens(model: object) -> int | None:
    """Return the minimum cacheable prompt size for ``model``, or None if unknown."""
    if not isinstance(model, str) or not model:
        return None
    name = model.lower()
    if "haiku" in name:
        return _HAIKU_MIN_TOKENS
    if "sonnet" in name or "opus" in name:
        return _SONNET_OPUS_MIN_TOKENS
    return None
