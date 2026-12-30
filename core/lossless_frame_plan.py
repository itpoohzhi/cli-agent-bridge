"""Чистый расчёт метаданных NDJSON-кадров без материализации всех кадров."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from core.lossless_chunker import iter_ndjson_frames
from core.resident_capacity_envelope import CapacityEnvelope, CapacityKind

__all__ = (
    "FramePlan",
    "build_capacity_from_plan",
    "estimate_ndjson_frame_plan",
)


@dataclass(frozen=True, slots=True)
class FramePlan:
    """Неизменяемый план разбиения текста промпта на NDJSON-кадры."""

    total_frames: int
    raw_utf8_bytes: int
    safe_frame_bytes: int
    max_chunks: int
    is_multi_chunk: bool = field(init=False)
    exceeds_limit: bool = field(init=False)

    def __post_init__(self) -> None:
        """Вычисляет производные флаги многокадровости и превышения лимита."""
        object.__setattr__(self, "is_multi_chunk", self.total_frames > 1)
        object.__setattr__(self, "exceeds_limit", self.total_frames > self.max_chunks)


def _count_frames_with_chunker(prompt_text: str, safe_frame_bytes: int) -> int:
    """Считает кадры через потоковый генератор без накопления списка в памяти."""
    count = 0
    for _frame in iter_ndjson_frames(prompt_text, safe_frame_bytes=safe_frame_bytes):
        count += 1
    return max(count, 1)


def _binary_search_frame_end(
    prompt_text: str,
    bounds: tuple[int, int, int],
    safe_frame_bytes: int,
    encoder: Callable[[str], bytes],
) -> int:
    """Находит максимальную правую границу кадра в полуинтервале [lo, hi)."""
    start, lo, hi = bounds
    right = hi - 1
    while lo < right:
        mid = (lo + right + 1) // 2
        if len(encoder(prompt_text[start:mid])) <= safe_frame_bytes:
            lo = mid
        else:
            right = mid - 1
    return lo


def _find_next_frame_end(
    prompt_text: str,
    start: int,
    safe_frame_bytes: int,
    encoder: Callable[[str], bytes],
) -> int:
    """Находит конец очередного среза, чей кадр укладывается в лимит байтов."""
    total_len = len(prompt_text)
    if len(encoder(prompt_text[start : start + 1])) > safe_frame_bytes:
        raise ValueError("Single character frame exceeds safe_frame_bytes")

    lo = start + 1
    step = 1
    hi = min(total_len, lo + step)
    while len(encoder(prompt_text[start:hi])) <= safe_frame_bytes:
        lo = hi
        if lo == total_len:
            return total_len
        step *= 2
        hi = min(total_len, lo + step)
    return _binary_search_frame_end(
        prompt_text,
        (start, lo, hi),
        safe_frame_bytes,
        encoder,
    )


def _count_frames_with_encoder(
    prompt_text: str,
    safe_frame_bytes: int,
    encoder: Callable[[str], bytes],
) -> int:
    """Потоково считает кадры с пользовательским энкодером одиночного кадра."""
    if len(encoder(prompt_text)) <= safe_frame_bytes:
        return 1
    if not prompt_text:
        raise ValueError("Empty frame exceeds safe_frame_bytes")

    total_len = len(prompt_text)
    start = 0
    count = 0
    while start < total_len:
        start = _find_next_frame_end(prompt_text, start, safe_frame_bytes, encoder)
        count += 1
    return max(count, 1)


def estimate_ndjson_frame_plan(
    prompt_text: str,
    *,
    safe_frame_bytes: int,
    max_chunks: int,
    single_frame_encoder: Callable[[str], bytes] | None = None,
) -> FramePlan:
    """Оценивает план кадров с учётом UTF-8 и JSON escaping без хранения кадров."""
    if safe_frame_bytes <= 0:
        raise ValueError("safe_frame_bytes must be positive")
    if max_chunks <= 0:
        raise ValueError("max_chunks must be positive")

    raw_utf8_bytes = len(prompt_text.encode("utf-8"))
    if single_frame_encoder is None:
        total_frames = _count_frames_with_chunker(prompt_text, safe_frame_bytes)
    else:
        total_frames = _count_frames_with_encoder(
            prompt_text,
            safe_frame_bytes,
            single_frame_encoder,
        )
    return FramePlan(
        total_frames=total_frames,
        raw_utf8_bytes=raw_utf8_bytes,
        safe_frame_bytes=safe_frame_bytes,
        max_chunks=max_chunks,
    )


def build_capacity_from_plan(
    plan: FramePlan,
    *,
    config_revision: str,
    delivered_bytes: int | None = 0,
) -> CapacityEnvelope:
    """Формирует конверт ёмкости из рассчитанного плана кадров."""
    if not config_revision.strip():
        raise ValueError("config_revision must be non-empty")
    if delivered_bytes is not None and delivered_bytes < 0:
        raise ValueError("delivered_bytes must be non-negative")
    if not plan.exceeds_limit:
        raise ValueError("plan does not exceed max_chunks limit")
    return CapacityEnvelope(
        kind=CapacityKind.WIRE_FRAMES,
        required=plan.total_frames,
        max_limit=plan.max_chunks,
        safe_frame_bytes=plan.safe_frame_bytes,
        config_revision=config_revision,
        delivered_bytes=delivered_bytes,
    )
