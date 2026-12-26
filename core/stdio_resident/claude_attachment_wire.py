"""Чистая сериализация пользовательского хода Claude stream-json и его вложений."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any, Final

from core.attachment_contract import (
    AttachmentBlock,
    AttachmentSet,
    AttachmentSettings,
    make_attachment_error,
)

MAX_CACHE_BLOCKS: Final = 4
_PPTX_MIME: Final = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def _encode_payload(
    content: str | list[dict[str, Any]], turn_context: Mapping[str, Any] | None
) -> bytes:
    payload: dict[str, Any] = {
        "type": "user",
        "message": {"role": "user", "content": content},
    }
    session_id = turn_context.get("session_id") if turn_context else None
    if isinstance(session_id, str) and session_id:
        payload["session_id"] = session_id
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


def _clean_text_block(item: object) -> dict[str, Any] | None:
    if not isinstance(item, Mapping) or item.get("type") != "text":
        return None
    text = item.get("text")
    if not isinstance(text, str):
        return None
    block: dict[str, Any] = {"type": "text", "text": text}
    raw = item.get("cache_control")
    if isinstance(raw, Mapping) and raw.get("type") == "ephemeral":
        control = {"type": "ephemeral"}
        ttl = raw.get("ttl")
        if isinstance(ttl, str) and ttl.strip():
            control["ttl"] = ttl.strip()
        block["cache_control"] = control
    return block


def _text_blocks(blocks: object) -> list[dict[str, Any]]:
    """Копирует только текст, исключая обход AttachmentSet через готовый source."""
    if not isinstance(blocks, (list, tuple)):
        return []
    result: list[dict[str, Any]] = []
    for item in blocks:
        block = _clean_text_block(item)
        if block is None:
            return []
        if block["text"]:
            result.append(block)
    return result


def _cached_text_blocks(blocks: object, limit: int = MAX_CACHE_BLOCKS) -> list[dict[str, Any]] | None:
    """В текстовом режиме выход за лимит возвращает ход к плоскому prompt."""
    content = _text_blocks(blocks)
    count = sum(1 for block in content if "cache_control" in block)
    return content if 1 <= count <= limit else None


def _attachment_text(prompt: str, blocks: object) -> list[dict[str, Any]]:
    """Сохраняет весь текст, снимая только избыточные точки кэширования."""
    content = _text_blocks(blocks)
    if not content and prompt:
        return [{"type": "text", "text": prompt}]
    cached = 0
    for block in content:
        if "cache_control" in block:
            cached += 1
            if cached > MAX_CACHE_BLOCKS:
                del block["cache_control"]
    return content


def encode_attachment_block(block: AttachmentBlock) -> dict[str, Any]:
    """Сериализует проверенное вложение без путей и служебных метаданных."""
    if block.mime.partition(";")[0].strip().lower() == _PPTX_MIME:
        raise make_attachment_error("office_conversion_failed", "raw PPTX must not enter Claude wire")
    if block.kind == "image" or (block.kind == "document" and block.mime == "application/pdf"):
        source_type = "base64"
        data = base64.b64encode(block.data).decode("ascii")
    elif block.kind == "document" and block.mime == "text/plain":
        source_type = "text"
        data = block.data.decode("utf-8")
    else:
        raise make_attachment_error("attachment_type_not_allowed", "unsupported Claude attachment")
    return {
        "type": block.kind,
        "source": {"type": source_type, "media_type": block.mime, "data": data},
    }


def encode_attachment_turn(
    prompt: str,
    attachment_set: AttachmentSet,
    turn_context: Mapping[str, Any] | None = None,
    settings: AttachmentSettings | None = None,
) -> bytes:
    """Собирает один JSONL-ход. Проверка лимитов settings предшествует сериализации."""
    context = turn_context or {}
    if not attachment_set.blocks and not attachment_set.markers:
        cached = _cached_text_blocks(context.get("claude_content_blocks"))
        return _encode_payload(cached or prompt, context)
    if context.get("suppress_builtin_tools") is False:
        raise make_attachment_error(
            "zero_canon_required", "attachments require Zero-Canon tools suppression"
        )

    content = _attachment_text(prompt, context.get("claude_content_blocks"))
    content.extend({"type": "text", "text": marker.text} for marker in attachment_set.markers)
    content.extend(encode_attachment_block(block) for block in attachment_set.blocks)
    return _encode_payload(content, context)
