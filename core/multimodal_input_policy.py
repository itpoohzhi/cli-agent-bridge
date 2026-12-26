"""Pure structural image accounting; estimates are heuristics, never token bounds.

BRIDGE_MULTIMODAL_CHARS_PER_TOKEN and BRIDGE_MULTIMODAL_IMAGE_TOKENS
configure estimation per call. Explicit options take precedence over the environment.
No image source is fetched or passed through text tokenization.
Validated attachment sets are costed from their own estimates, never from bytes.
"""

from __future__ import annotations

# pyright: strict

import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict, Unpack, cast

from core.attachment_contract import AttachmentSet, AttachmentSettings

OMITTED_IMAGE_PLACEHOLDER = "[image omitted during compaction]"
SANITIZED_IMAGE_URL = "https://example.invalid/assets/synthetic-chart.png"
_IMAGE_TYPES = ("image_url", "input_image", "image")


class EstimateOptions(TypedDict, total=False):
    chars_per_token: float
    image_tokens: int


class CandidateAdmissionOptions(TypedDict, total=False):
    supports_images: bool
    max_images: int | None
    context_window: int | None
    output_tokens: int


@dataclass(frozen=True, slots=True)
class MultimodalInputEstimate:
    image_count: int
    text_characters: int
    text_tokens: int
    image_tokens: int
    estimated_input_tokens: int
    estimate_provenance: str = "structural"


@dataclass(frozen=True, slots=True)
class MultimodalCompactionRequest:
    payload: dict[str, object]
    image_count: int
    estimated_input_tokens: int
    alias: str
    strip_images: bool
    omitted_image_count: int
    retained_image_count: int
    text_tokens: int
    image_tokens: int
    estimate_provenance: str = "structural"


def _image(block: Mapping[str, object]) -> bool:
    kind = block.get("type")
    return kind in _IMAGE_TYPES and any(
        key in block for key in ("image_url", "source", "image", "url", "data")
    )


def _content_payload(value: object) -> object:
    """Enter only message content; schemas and request controls are opaque."""
    if isinstance(value, Mapping):
        block = cast(Mapping[str, object], value)
        if "messages" in block:
            messages = block["messages"]
            if isinstance(messages, (list, tuple)):
                return [
                    cast(Mapping[str, object], m).get("content")
                    for m in cast(Sequence[object], messages)
                    if isinstance(m, Mapping)
                ]
        return block.get("content", cast(object, block))
    return value


def _measure(value: object) -> tuple[int, int]:
    if isinstance(value, Mapping):
        block = cast(Mapping[str, object], value)
        if _image(block):
            return 0, 1
        parts = (
            _measure(child)
            for key, child in block.items()
            if key
            not in (
                "tools",
                "functions",
                "response_format",
                "parameters",
                "properties",
                "$defs",
            )
        )
    elif isinstance(value, (list, tuple)):
        parts = (_measure(child) for child in cast(Sequence[object], value))
    elif isinstance(value, str):
        return len(value), 0
    else:
        return 0, 0
    characters, images = 0, 0
    for text_count, image_count in parts:
        characters += text_count
        images += image_count
    return characters, images


def count_input_images(payload: object) -> int:
    """Count image blocks recursively, including nested tool results, once each."""
    return _measure(_content_payload(payload))[1]


def _estimation_settings(options: EstimateOptions) -> tuple[float, int]:
    # Heuristic SSOT: 3 chars/token rounds visible text conservatively; configurable.
    ratio = float(
        options.get(
            "chars_per_token", os.environ.get("BRIDGE_MULTIMODAL_CHARS_PER_TOKEN", "3")
        )
    )
    # Heuristic SSOT: 1024 tokens/image reserves a coarse visual allowance.
    cost = options.get("image_tokens")
    if cost is None:
        cost = int(os.environ.get("BRIDGE_MULTIMODAL_IMAGE_TOKENS", "1024"))
    if not math.isfinite(ratio) or ratio <= 0:
        raise ValueError("chars_per_token must be positive and finite")
    return ratio, _nonnegative(cost)


def estimate_multimodal_input(
    payload: object, **options: Unpack[EstimateOptions]
) -> MultimodalInputEstimate:
    """Estimate visible strings plus configured per-image cost, excluding sources."""
    ratio, cost = _estimation_settings(options)
    characters, images = _measure(_content_payload(payload))
    text_tokens = math.ceil(characters / ratio)
    image_tokens = images * cost
    return MultimodalInputEstimate(
        images, characters, text_tokens, image_tokens, text_tokens + image_tokens
    )


def estimate_attachment_set_tokens(
    attachment_set: AttachmentSet, settings: AttachmentSettings
) -> int:
    """Sum validated block estimates and marker text; bytes are never tokenized.

    Block estimates were already computed under settings during validation.
    """
    chars_per_token = max(settings.marker_chars_per_token, 1)
    blocks = sum(block.token_estimate for block in attachment_set.blocks)
    markers = sum(
        math.ceil(len(marker.text) / chars_per_token) for marker in attachment_set.markers
    )
    return blocks + markers


@dataclass(frozen=True, slots=True)
class AttachmentCapabilityFields:
    image_tokens: int
    document_tokens: int | None

    def as_dict(self) -> dict[str, int]:
        """Omit the document estimate when the passport has no page ceiling."""
        fields = {"image_tokens": self.image_tokens}
        if self.document_tokens is not None:
            fields["document_tokens"] = self.document_tokens
        return fields


def attachment_capability_fields(settings: AttachmentSettings) -> AttachmentCapabilityFields:
    """Estimate per-attachment costs at the configured modality limits."""
    pages = settings.max_pdf_pages
    document_tokens = (
        settings.pdf_base_tokens + settings.pdf_tokens_per_page * pages
        if pages > 0 else None
    )
    return AttachmentCapabilityFields(settings.image_tokens_max, document_tokens)


def _copy_payload(value: object, strip_images: bool) -> object:
    if isinstance(value, Mapping):
        block = cast(Mapping[str, object], value)
        if strip_images and (_image(block)):
            kind = "input_text" if block.get("type") == "input_image" else "text"
            return {"type": kind, "text": OMITTED_IMAGE_PLACEHOLDER}
        return {
            key: _copy_payload(child, strip_images)
            if key
            not in (
                "tools",
                "functions",
                "response_format",
                "parameters",
                "$defs",
                "properties",
            )
            else child
            for key, child in block.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _copy_payload(child, strip_images)
            for child in cast(Sequence[object], value)
        ]
    return value


def prepare_multimodal_compaction_request(
    payload: Mapping[str, object],
    alias: str = "",
    strip_images: bool = False,
    **options: Unpack[EstimateOptions],
) -> MultimodalCompactionRequest:
    """Copy a JSON request, optionally replacing images with valid text blocks.

    image_count describes the original input; token estimates describe the
    returned payload. The alias is metadata and never selects policy implicitly.
    """
    images = count_input_images(payload)
    prepared = dict(payload)
    messages = payload.get("messages")
    if isinstance(messages, (list, tuple)):
        prepared["messages"] = [
            {
                **cast(Mapping[str, object], message),
                "content": _copy_payload(
                    cast(Mapping[str, object], message).get("content"), strip_images
                ),
            }
            if isinstance(message, Mapping) and "content" in message
            else message
            for message in cast(Sequence[object], messages)
        ]
    estimate = estimate_multimodal_input(prepared, **options)
    return MultimodalCompactionRequest(
        payload=prepared,
        image_count=images,
        estimated_input_tokens=estimate.estimated_input_tokens,
        alias=alias,
        strip_images=strip_images,
        omitted_image_count=images if strip_images else 0,
        retained_image_count=estimate.image_count,
        text_tokens=estimate.text_tokens,
        image_tokens=estimate.image_tokens,
    )


def _nonnegative(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("admission limits must be nonnegative integers")
    return value


def candidate_admission_reason(
    estimate: MultimodalInputEstimate, **options: Unpack[CandidateAdmissionOptions]
) -> str | None:
    """Return a local rejection reason; no quota state or network I/O is involved.

    Use an estimate of the prepared request so omitted images do not exclude
    text candidates. Structural context admission remains a heuristic.
    """
    maximum = options.get("max_images")
    context = options.get("context_window")
    output = _nonnegative(options.get("output_tokens", 0))
    if maximum is not None:
        maximum = _nonnegative(maximum)
    if context is not None:
        context = _nonnegative(context)
    if estimate.image_count and not options.get("supports_images", False):
        return "image_unsupported"
    if maximum is not None and estimate.image_count > maximum:
        return "image_limit_exceeded"
    if context is not None and estimate.estimated_input_tokens + output > context:
        return "context_window_exceeded"
    return None
