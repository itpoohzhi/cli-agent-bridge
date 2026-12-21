"""Агент-агностичный план кадров холодного хода и ACK-гейт доставки (BND-001: zero I/O).

Мост между resident-кодировщиком одного кадра и lossless-чанкером: решает,
когда промпт доставляется одним кадром (байт-в-байт как сегодня), а когда
framed-чанками <=safe_frame_bytes, и классифицирует результаты фазы ACK.
Не импортирует `adapters/` и не знает про конкретного агента.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum
from typing import Final

from core.context_overflow_wire import OVERFLOW_ERROR_CODE, OVERFLOW_HTTP_STATUS
from core.lossless_chunk_framing import framing_nonce_for_text, iter_framed_ndjson_frames
from core.lossless_contracts import ChunkFrame, LosslessLimits
from core.resident_identity import ResidentRequestError

__all__ = ("AckAction", "SyntheticAckGate", "TurnFramePlan", "build_cold_turn_frames")

# Единственный кадр по контракту RATCHET-CTX-OVERFLOW-001: resident-кодировщик
# поднимает ровно этот типизированный отказ (413/context_length_exceeded) при
# превышении hard-клампа; любое иное ResidentRequestError пробрасывается наружу.
_FRAME_OVERFLOW_CODES: Final[frozenset[object]] = frozenset({OVERFLOW_ERROR_CODE})


class AckAction(str, Enum):
    """Классификация одного декодированного события в фазе ACK-доставки."""

    ACK_CONSUMED = "ack_consumed"
    ACK_ERROR = "ack_error"
    SURFACE = "surface"
    SUPPRESS_DELTA = "suppress_delta"


@dataclass(frozen=True, slots=True)
class TurnFramePlan:
    """Неизменяемый план доставки одного хода: кадры и их ACK-структура."""

    frames: tuple[bytes, ...]
    synthetic_count: int
    chunk_count: int
    total_prompt_bytes: int


@dataclass(frozen=True, slots=True)
class SyntheticAckGate:
    """Иммутабельный гейт фазы ACK: поглощает первые K synthetic-результатов."""

    pending_acks: int

    def feed(self, is_terminal: bool, has_error: bool) -> AckAction:
        """Чистая классификация события без мутации собственного состояния."""
        if self.pending_acks <= 0:
            return AckAction.SURFACE
        if not is_terminal:
            return AckAction.SUPPRESS_DELTA
        return AckAction.ACK_ERROR if has_error else AckAction.ACK_CONSUMED

    def consume_ack(self) -> SyntheticAckGate:
        """Возвращает гейт с одним потреблённым ACK (без мутации исходного)."""
        return replace(self, pending_acks=max(0, self.pending_acks - 1))


def _encode_single_frame(
    single_frame_encoder: Callable[[str], bytes], prompt: str
) -> bytes | None:
    """Кадр одним куском или `None`, если он превышает hard-кламп кодировщика."""
    try:
        return single_frame_encoder(prompt)
    except ResidentRequestError as exc:
        if exc.http_status == OVERFLOW_HTTP_STATUS and exc.code in _FRAME_OVERFLOW_CODES:
            return None
        raise


def _framed_plan(
    prompt: str,
    *,
    limits: LosslessLimits,
    framing_enabled: bool,
    tool_emulation: bool,
    epoch: int,
) -> TurnFramePlan:
    frames: list[ChunkFrame] = list(
        iter_framed_ndjson_frames(
            prompt,
            safe_frame_bytes=limits.safe_frame_bytes,
            max_chunks=limits.max_chunks,
            epoch=epoch,
            nonce=framing_nonce_for_text(prompt),
            framing_enabled=framing_enabled,
            tool_emulation=tool_emulation,
        )
    )
    synthetic = sum(1 for frame in frames if frame.is_synthetic)
    total_bytes = len(prompt.encode("utf-8"))
    return TurnFramePlan(
        frames=tuple(frame.ndjson_bytes for frame in frames),
        synthetic_count=synthetic,
        chunk_count=len(frames),
        total_prompt_bytes=total_bytes,
    )


def build_cold_turn_frames(
    prompt: str,
    *,
    single_frame_encoder: Callable[[str], bytes],
    limits: LosslessLimits,
    framing_enabled: bool,
    tool_emulation: bool,
    epoch: int = 1,
) -> TurnFramePlan:
    """План доставки хода: один кадр, если он проходит hard-кламп, иначе чанки.

    Кадр в (safe_frame_bytes, hard_frame_clamp_bytes] допустим одним куском —
    это сохраняет байт-в-байт текущее поведение всех работающих запросов.
    При `limits.lossless_enabled=False` кодировщик вызывается без перехвата:
    переполнение поднимает его собственный 413 (kill-switch = статус-кво).
    `ChunkLimitExceededError` не глотается: вызывающий слой конвертирует отказ.
    `epoch` — протокольная константа FSM чанков (fresh cold-процесс = 1,
    как дефолт `iter_framed_ndjson_frames`), а не эксплуатационный параметр:
    сознательно не выносится в env/конфиг и не подлежит настройке.
    """
    if not limits.lossless_enabled:
        encoded = single_frame_encoder(prompt)
        return TurnFramePlan(
            frames=(encoded,),
            synthetic_count=0,
            chunk_count=1,
            total_prompt_bytes=len(prompt.encode("utf-8")),
        )
    encoded = _encode_single_frame(single_frame_encoder, prompt)
    if encoded is not None and len(encoded) <= limits.hard_frame_clamp_bytes:
        return TurnFramePlan(
            frames=(encoded,),
            synthetic_count=0,
            chunk_count=1,
            total_prompt_bytes=len(prompt.encode("utf-8")),
        )
    return _framed_plan(
        prompt,
        limits=limits,
        framing_enabled=framing_enabled,
        tool_emulation=tool_emulation,
        epoch=epoch,
    )
