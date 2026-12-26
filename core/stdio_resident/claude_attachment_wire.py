"""Чистая сериализация пользовательского хода Claude stream-json и его вложений."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from core.attachment_contract import (
    PDF_MIME,
    PPTX_MIME,
    TEXT_MIME,
    AttachmentBlock,
    AttachmentSet,
    AttachmentSettings,
    make_attachment_error,
)
from core.delivery_methods import has_attachments

MAX_CACHE_BLOCKS: Final = 4


@dataclass(frozen=True, slots=True)
class WireCacheControl:
    ttl: str | None = None


@dataclass(frozen=True, slots=True)
class WireTextBlock:
    text: str
    cache_control: WireCacheControl | None = None

    def as_dict(self) -> dict[str, object]:
        block: dict[str, object] = {"type": "text", "text": self.text}
        if self.cache_control is not None:
            control = {"type": "ephemeral"}
            if self.cache_control.ttl is not None:
                control["ttl"] = self.cache_control.ttl
            block["cache_control"] = control
        return block


@dataclass(frozen=True, slots=True)
class WireAttachmentSource:
    type: Literal["base64", "text"]
    media_type: str
    data: str


@dataclass(frozen=True, slots=True)
class WireAttachmentBlock:
    type: Literal["image", "document"]
    source: WireAttachmentSource

    def as_dict(self) -> dict[str, object]:
        source = self.source
        return {
            "type": self.type,
            "source": {"type": source.type, "media_type": source.media_type, "data": source.data},
        }


@dataclass(frozen=True, slots=True)
class WireUserTurn:
    content: str | tuple[WireTextBlock | WireAttachmentBlock, ...]
    session_id: str | None = None


def _serialize_user_turn(turn: WireUserTurn) -> bytes:
    # В .venv нет orjson и msgspec. stdlib json вызывается один раз на ход,
    # вне цикла стриминга, с исходными разделителями для побайтовой совместимости.
    import json

    content = turn.content
    payload: dict[str, object] = {
        "type": "user",
        "message": {
            "role": "user",
            "content": content if isinstance(content, str) else [block.as_dict() for block in content],
        },
    }
    if turn.session_id:
        payload["session_id"] = turn.session_id
    return json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"


def _encode_payload(
    content: str | tuple[WireTextBlock | WireAttachmentBlock, ...],
    turn_context: Mapping[str, object] | None,
) -> bytes:
    session_id = turn_context.get("session_id") if turn_context else None
    turn = WireUserTurn(content, session_id if isinstance(session_id, str) else None)
    return _serialize_user_turn(turn)


def _clean_text_block(item: object) -> WireTextBlock | None:
    if not isinstance(item, Mapping) or item.get("type") != "text":
        return None
    text = item.get("text")
    if not isinstance(text, str):
        return None
    control = None
    raw = item.get("cache_control")
    if isinstance(raw, Mapping) and raw.get("type") == "ephemeral":
        ttl = raw.get("ttl")
        control = WireCacheControl((ttl.strip() or None) if isinstance(ttl, str) else None)
    return WireTextBlock(text, control)


def _text_blocks(blocks: object) -> list[WireTextBlock]:
    """Копирует только текст, исключая обход AttachmentSet через готовый source."""
    if not isinstance(blocks, (list, tuple)):
        return []
    result: list[WireTextBlock] = []
    for item in blocks:
        block = _clean_text_block(item)
        if block is None:
            return []
        if block.text:
            result.append(block)
    return result


def _cached_text_blocks(blocks: object, limit: int = MAX_CACHE_BLOCKS) -> tuple[WireTextBlock, ...] | None:
    """В текстовом режиме выход за лимит возвращает ход к плоскому prompt."""
    content = _text_blocks(blocks)
    count = sum(1 for block in content if block.cache_control is not None)
    return tuple(content) if 1 <= count <= limit else None


def _attachment_text(prompt: str, blocks: object) -> list[WireTextBlock]:
    """Сохраняет весь текст, снимая только избыточные точки кэширования."""
    content = _text_blocks(blocks)
    if not content and prompt:
        return [WireTextBlock(prompt)]
    cached = 0
    for index, block in enumerate(content):
        if block.cache_control is not None:
            cached += 1
            if cached > MAX_CACHE_BLOCKS:
                content[index] = WireTextBlock(block.text)
    return content


def _attachment_block(block: AttachmentBlock) -> WireAttachmentBlock:
    """Сериализует проверенное вложение без путей и служебных метаданных."""
    if block.mime.partition(";")[0].strip().lower() == PPTX_MIME:
        raise make_attachment_error("office_conversion_failed", "raw PPTX must not enter Claude wire")
    if block.kind == "image" or (block.kind == "document" and block.mime == PDF_MIME):
        source_type = "base64"
        data = base64.b64encode(block.data).decode("ascii")
    elif block.kind == "document" and block.mime == TEXT_MIME:
        source_type = "text"
        data = block.data.decode("utf-8")
    else:
        raise make_attachment_error("attachment_type_not_allowed", "unsupported Claude attachment")
    return WireAttachmentBlock(block.kind, WireAttachmentSource(source_type, block.mime, data))


def encode_attachment_block(block: AttachmentBlock) -> dict[str, object]:
    """Сохраняет словарный интерфейс кодирования отдельного блока."""
    return _attachment_block(block).as_dict()


def _zero_canon_arg_allowed(
    argv: Sequence[object], index: int, arg: object, tools_index: int | None,
) -> bool:
    if not isinstance(arg, str) or arg in ("--", "--add-dir"):
        return False
    if arg.startswith(("--add-dir=", "--tools=", "--no-session-persistence=")):
        return False
    if arg == "--tools":
        return tools_index is None and index + 1 < len(argv) and argv[index + 1] == ""
    # У вариативного --tools после пустой строки не должно быть второго значения.
    return tools_index is None or index != tools_index + 2 or arg.startswith("-")


def _zero_canon_argv(argv: object) -> bool:
    if not isinstance(argv, Sequence) or isinstance(argv, (str, bytes)):
        return False
    tools_index: int | None = None
    no_persistence = False
    for index, arg in enumerate(argv):
        if not _zero_canon_arg_allowed(argv, index, arg, tools_index):
            return False
        if arg == "--no-session-persistence":
            no_persistence = True
        if arg == "--tools":
            tools_index = index
    return tools_index is not None and no_persistence


def encode_attachment_turn(
    prompt: str,
    attachment_set: AttachmentSet,
    turn_context: Mapping[str, object] | None = None,
    settings: AttachmentSettings | None = None,
) -> bytes:
    """Собирает один JSONL-ход из проверенного набора вложений."""
    context = turn_context or {}
    if not has_attachments(attachment_set):
        cached = _cached_text_blocks(context.get("claude_content_blocks"))
        return _encode_payload(cached or prompt, context)
    if context.get("suppress_builtin_tools") is not True or (
        "cli_argv" in context and not _zero_canon_argv(context["cli_argv"])
    ):
        raise make_attachment_error(
            "zero_canon_required", "attachments require Zero-Canon tools suppression"
        )

    content = (
        *_attachment_text(prompt, context.get("claude_content_blocks")),
        *(WireTextBlock(marker.text) for marker in attachment_set.markers),
        *(_attachment_block(block) for block in attachment_set.blocks),
    )
    return _encode_payload(content, context)
