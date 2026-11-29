"""Unified stdlib V1 DTO contracts (K1/K2/K7): zero pydantic/jsonschema runtime deps."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from core.backend_routing_models import (
    ToolCall as ToolCall,
    ToolFunction as ToolFunction,
    Usage as Usage,
)

CONTRACT_SCHEMA_VERSION = "v1"
_EMPTY: Mapping[str, Any] = MappingProxyType({})
_REQ_KEYS = frozenset(
    {"model", "messages", "stream", "tools", "tool_choice", "max_tokens", "temperature"}
)
_MSG_KEYS = frozenset({"role", "content", "name", "tool_call_id", "tool_calls"})


def _freeze(data: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return MappingProxyType(dict(data)) if data else _EMPTY


def _seq_maps(val: object) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(val, Sequence) or isinstance(val, (str, bytes, bytearray)):
        return ()
    return tuple(MappingProxyType(dict(x)) for x in val if isinstance(x, Mapping))


def _first_str(data: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        if val := data.get(key):
            return str(val)
    return ""


def _parse_choice(raw: object) -> str | Mapping[str, Any] | None:
    if isinstance(raw, Mapping):
        return MappingProxyType(dict(raw))
    return raw if isinstance(raw, str) else None


def _opt_float(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


class FinishReason(StrEnum):
    STOP = "stop"
    LENGTH = "length"
    TOOL_CALLS = "tool_calls"
    CONTENT_FILTER = "content_filter"
    ERROR = "error"
    CANCELLED = "cancelled"


class ReceiptStatus(StrEnum):
    OK = "ok"
    TRUNCATED = "truncated"
    REJECTED = "rejected"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class ImagePart:
    mime: str = ""
    url: str = ""
    name: str = ""
    detail: str = ""
    sha256: str = ""
    data: bytes = field(default=b"", repr=False)


def _image_part_from_block(block: Mapping[str, Any]) -> ImagePart | None:
    kind = str(block.get("type") or "").strip().lower()
    if kind == "image_url":
        raw = block.get("image_url")
        if isinstance(raw, Mapping):
            return ImagePart(
                mime=_first_str(raw, "mime", "media_type"),
                url=_first_str(raw, "url"),
                detail=_first_str(raw, "detail"),
            )
        return ImagePart(url=raw) if isinstance(raw, str) else None
    if kind in {"image", "input_image"}:
        return ImagePart(
            mime=_first_str(block, "mime", "media_type"),
            url=_first_str(block, "image_url", "url"),
            name=_first_str(block, "name"),
            sha256=_first_str(block, "sha256"),
        )
    return None


@dataclass(frozen=True, slots=True)
class PromptPayload:
    """Мультимодальный промпт: сохраняет текст, изображения и сырые content-блоки."""

    text: str = ""
    images: tuple[ImagePart, ...] = ()
    raw_parts: tuple[Mapping[str, Any], ...] = ()

    @property
    def has_images(self) -> bool:
        return bool(self.images)

    @property
    def is_multimodal(self) -> bool:
        return bool(self.images or self.raw_parts)

    @classmethod
    def from_raw(cls, raw: object) -> PromptPayload:
        if raw is None or isinstance(raw, str):
            return cls(text=raw or "")
        if not isinstance(raw, Sequence) or isinstance(raw, (bytes, bytearray)):
            return cls(text=str(raw))
        texts: list[str] = []
        images: list[ImagePart] = []
        parts: list[Mapping[str, Any]] = []
        for item in raw:
            if not isinstance(item, Mapping):
                texts.append(str(item))
                continue
            parts.append(MappingProxyType(dict(item)))
            if isinstance(part_text := item.get("text"), str):
                texts.append(part_text)
            if (img := _image_part_from_block(item)) is not None:
                images.append(img)
        return cls("\n".join(texts), tuple(images), tuple(parts))

    def to_wire_content(self) -> str | list[dict[str, Any]]:
        return [dict(p) for p in self.raw_parts] if self.raw_parts else self.text


@dataclass(frozen=True, slots=True)
class ChatMessageV1:
    role: str
    content: PromptPayload | None = None
    name: str = ""
    tool_call_id: str = ""
    tool_calls: tuple[Mapping[str, Any], ...] = ()
    extra: Mapping[str, Any] = field(default_factory=lambda: _EMPTY)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ChatMessageV1:
        raw_content = raw.get("content")
        extra = {k: v for k, v in raw.items() if k not in _MSG_KEYS}
        return cls(
            role=str(raw.get("role") or ""),
            content=None
            if raw_content is None
            else PromptPayload.from_raw(raw_content),
            name=str(raw.get("name") or ""),
            tool_call_id=str(raw.get("tool_call_id") or ""),
            tool_calls=_seq_maps(raw.get("tool_calls")),
            extra=_freeze(extra),
        )

    def to_wire_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {**self.extra, "role": self.role}
        if self.content is not None:
            out["content"] = self.content.to_wire_content()
        for key, val in (("name", self.name), ("tool_call_id", self.tool_call_id)):
            if val:
                out[key] = val
        if self.tool_calls:
            out["tool_calls"] = [dict(c) for c in self.tool_calls]
        return out


@dataclass(frozen=True, slots=True)
class ChatCompletionRequest:
    """Ingress-запрос с мешком `passthrough_extra` для расширений клиентов."""

    model: str
    messages: tuple[ChatMessageV1, ...]
    stream: bool = False
    tools: tuple[Mapping[str, Any], ...] = ()
    tool_choice: str | Mapping[str, Any] | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    request_id: str = ""
    passthrough_extra: Mapping[str, Any] = field(default_factory=lambda: _EMPTY)

    @classmethod
    def from_mapping(
        cls, payload: Mapping[str, Any], *, request_id: str = ""
    ) -> ChatCompletionRequest:
        msgs = tuple(
            ChatMessageV1.from_mapping(m) for m in _seq_maps(payload.get("messages"))
        )
        raw_max = payload.get("max_tokens")
        extra = {k: v for k, v in payload.items() if k not in _REQ_KEYS}
        return cls(
            model=str(payload.get("model") or ""),
            messages=msgs,
            stream=bool(payload.get("stream", False)),
            tools=_seq_maps(payload.get("tools")),
            tool_choice=_parse_choice(payload.get("tool_choice")),
            max_tokens=raw_max if type(raw_max) is int else None,
            temperature=_opt_float(payload.get("temperature")),
            request_id=request_id,
            passthrough_extra=_freeze(extra),
        )

    def to_wire_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            **self.passthrough_extra,
            "model": self.model,
            "messages": [m.to_wire_dict() for m in self.messages],
            "stream": self.stream,
        }
        if self.tools:
            out["tools"] = [dict(t) for t in self.tools]
        tc = self.tool_choice
        if tc is not None:
            out["tool_choice"] = dict(tc) if isinstance(tc, Mapping) else tc
        for k, v in (
            ("max_tokens", self.max_tokens),
            ("temperature", self.temperature),
        ):
            if v is not None:
                out[k] = v
        return out


@dataclass(frozen=True, slots=True)
class SlidingWindowPolicy:
    idle_timeout_s: float = 300.0
    safety_cap_s: float = 3600.0
    heartbeat_interval_s: float = 12.0
    reset_on_activity: bool = True

    def validate(self) -> tuple[str, ...]:
        pairs = (
            ("idle_timeout_s", self.idle_timeout_s),
            ("safety_cap_s", self.safety_cap_s),
            ("heartbeat_interval_s", self.heartbeat_interval_s),
        )
        errors = [f"{k}_invalid" for k, v in pairs if not (math.isfinite(v) and v > 0)]
        if not errors and self.safety_cap_s < self.idle_timeout_s:
            errors.append("safety_cap_below_idle")
        return tuple(errors)


@dataclass(frozen=True, slots=True)
class TurnEnvelope:
    """Чистый конверт хода (K2) без `handler: object` и без утечек `Any`."""

    turn_id: str
    request_id: str
    model: str
    prompt: PromptPayload
    history_digest: str
    canon_version: str
    subagent_id: str = ""
    effort: str = ""
    stream: bool = False
    sliding_window: SlidingWindowPolicy = field(default_factory=SlidingWindowPolicy)
    backend: str = ""
    conversation_id: str = ""
    cache_key: str = ""
    emulate_tools: bool = False


@dataclass(frozen=True, slots=True)
class TurnResultV1:
    turn_id: str
    request_id: str
    content: str = ""
    reasoning_content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: FinishReason = FinishReason.STOP
    usage: Usage = field(default_factory=Usage)
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class ReceiptEnvelope:
    """Квитанция доставки и потерь (K7)."""

    receipt_id: str
    request_id: str
    turn_id: str
    canon_version: str
    history_digest: str
    status: ReceiptStatus = ReceiptStatus.OK
    input_bytes: int = 0
    delivered_bytes: int = 0
    dropped_bytes: int = 0
    http_status: int = 200
    error_code: str | None = None
    schema_version: str = CONTRACT_SCHEMA_VERSION
