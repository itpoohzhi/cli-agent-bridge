"""Token estimation and cache floor helpers backed by core.prompt_cache_policy (AD-007).

The estimates are heuristics, not exact tokenizer counts.
"""

from __future__ import annotations

from typing import cast

from core import prompt_cache_policy as _policy


def estimate_tokens(text: str, corpus_class: str | None = None) -> int:
    """Estimate the token count of ``text`` via active SSOT weights."""
    return _policy.estimate_tokens(text, corpus_class=corpus_class)


def estimate_anthropic_tokens(text: str, corpus_class: str | None = None) -> int:
    """Estimate token count for ``text``, delegating to ``core.prompt_cache_policy``."""
    return _policy.estimate_tokens(text, corpus_class=corpus_class)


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


def content_tokens(content: object, corpus_class: str | None = None) -> int:
    """Estimate tokens for a str or a list of text blocks.

    Non-text blocks and unsupported types contribute nothing.
    """
    if isinstance(content, str):
        return estimate_tokens(content, corpus_class=corpus_class)
    if isinstance(content, list):
        blocks = cast("list[object]", content)
        return estimate_tokens("".join(_block_text(b) for b in blocks), corpus_class=corpus_class)
    return 0


def min_cache_tokens(model: object) -> int | None:
    """Return the minimum cacheable prompt size for ``model``, or None if unknown."""
    if not isinstance(model, str) or not model:
        return None
    haiku_floor, sonnet_floor = _policy.get_token_floors()
    name = model.lower()
    if "haiku" in name:
        return haiku_floor
    if "sonnet" in name or "opus" in name:
        return sonnet_floor
    return None


def is_known_claude_model(model: object) -> bool:
    """Return True when ``model`` is a Claude model with a known token floor."""
    return _policy.is_claude_family(model) and min_cache_tokens(model) is not None


def min_cache_chars(model: object = None) -> int:
    """Return the direct character threshold for ``model`` from active SSOT limits."""
    limits = _policy.get_breakpoint_limits()
    if is_known_claude_model(model):
        name = str(model).lower()
        if "haiku" in name:
            return limits["min_chars_direct_haiku"]
        return limits["min_chars_direct_sonnet_opus"]
    return limits["min_chars_direct_default"]
