from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from core.gopro_errors import GoProErrorMapping, GoProUpstreamError, upstream_premature_length, upstream_invalid_response
from core.backend_adapter import PreSendTransientError
from core.gopro_codec_history import GoProRequestError
from core.gopro_session import GoProSessionError
from core.gopro_limits import GoProLimits

FINISH_REASON_LENGTH = "length"


@dataclass(frozen=True, slots=True)
class StreamFrameSignal:
    """Нормализованные признаки одного выданного SSE-кадра."""

    content_seen: bool = False
    tool_calls_seen: bool = False
    reasoning_chars: int = 0
    finish_reason: str | None = None
    is_error: bool = False


@dataclass(slots=True)
class PrematureLengthGuard:
    """Ограниченный линейный буфер одного upstream-обмена, без разбора wire."""

    buffer_max_chars: int
    max_completion_tokens: int
    requested_max_tokens: int
    buffer_max_frames: int
    buffer_max_bytes: int
    committed: bool = False
    reasoning_chars: int = 0
    content_seen: bool = False
    tool_calls_seen: bool = False
    saw_length_finish: bool = False
    pending: list[str] = field(default_factory=list)
    pending_bytes: int = 0

    @classmethod
    def from_limits(cls, limits: GoProLimits, requested_max_tokens: int) -> PrematureLengthGuard:
        return cls(
            limits.premature_length_buffer_max_chars,
            limits.premature_length_max_completion_tokens,
            requested_max_tokens,
            limits.premature_length_buffer_max_frames,
            limits.premature_length_buffer_max_bytes,
        )

    def _commit(self) -> list[str]:
        self.committed = True
        frames, self.pending = self.pending, []
        self.pending_bytes = 0
        return frames

    def feed(self, frames: list[str], signals: Sequence[StreamFrameSignal]) -> list[str]:
        """Выдаёт префикс ровно один раз; несовпадение сигналов — fail-open."""
        if self.committed:
            return frames
        if len(frames) != len(signals) or self.requested_max_tokens <= self.max_completion_tokens:
            return self._commit() + frames
        output: list[str] = []
        for frame, signal in zip(frames, signals, strict=True):
            if self.committed:
                output.append(frame)
                continue
            self.pending.append(frame)
            self.pending_bytes += len(frame.encode("utf-8"))
            self.reasoning_chars += signal.reasoning_chars
            self.content_seen |= signal.content_seen
            self.tool_calls_seen |= signal.tool_calls_seen
            self.saw_length_finish |= signal.finish_reason == FINISH_REASON_LENGTH
            if (
                self.content_seen
                or self.tool_calls_seen
                or signal.is_error
                or self.reasoning_chars > self.buffer_max_chars
                or (signal.finish_reason is not None and signal.finish_reason != FINISH_REASON_LENGTH)
                or len(self.pending) > self.buffer_max_frames
                or self.pending_bytes > self.buffer_max_bytes
            ):
                output.extend(self._commit())
        return output

    def finalize(self, usage: Mapping[str, object] | None) -> tuple[list[str], bool]:
        """Отбрасывает только короткое reasoning-only length до commit."""
        if self.committed:
            return [], False
        count = usage.get("completion_tokens") if usage is not None else None
        completion = count if isinstance(count, int) and not isinstance(count, bool) else None
        triggered = (
            self.requested_max_tokens > self.max_completion_tokens
            and self.saw_length_finish
            and not self.content_seen
            and not self.tool_calls_seen
            and self.reasoning_chars <= self.buffer_max_chars
            and (completion is None or 0 <= completion <= self.max_completion_tokens)
        )
        frames = self._commit()
        return ([], True) if triggered else (frames, False)


def resolve_requested_max_tokens(sanitized_body: Mapping[str, object], catalog_max_tokens: int, limits: GoProLimits) -> int:
    """Повторяет приоритет и clamp валидированных опций обоих кодеков."""
    if catalog_max_tokens <= 0:
        raise ValueError("gopro_requested_max_tokens_invalid")
    raw = sanitized_body.get("max_completion_tokens")
    if raw is None:
        raw = sanitized_body.get("max_tokens")
    if raw is None:
        return min(limits.default_max_tokens, catalog_max_tokens)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError("gopro_requested_max_tokens_invalid")
    return min(raw, catalog_max_tokens)


def run_guarded_exchange(attempt: Callable[[], bool], max_retries: int, client_gone: Callable[[], bool], on_retry: Callable[[int, int], None]) -> None:
    """Повторяет только отброшенные попытки; эффекты принадлежат callbacks."""
    for number in range(1, max_retries + 2):
        if client_gone():
            return
        if not attempt() or client_gone():
            return
        if number > max_retries:
            raise GoProUpstreamError(upstream_premature_length())
        on_retry(number, max_retries)


def map_exchange_error(error: Exception) -> GoProErrorMapping:
    if isinstance(error, PreSendTransientError):
        return GoProErrorMapping(error.status_code or 503, "upstream_unavailable", "server_error", "GoPro transport unavailable", True, True)
    if isinstance(error, GoProRequestError):
        return GoProErrorMapping(error.status, error.code, "invalid_request_error", "Invalid GoPro request", False, False)
    if isinstance(error, GoProSessionError):
        return GoProErrorMapping(400, "invalid_request", "invalid_request_error", "Invalid GoPro request", False, False)
    if isinstance(error, GoProUpstreamError):
        return error.mapping
    return upstream_invalid_response("gopro_configuration_invalid")


class FrameSignalBuffer:
    """Опциональная очередь признаков; OFF не создаёт сигналы кадров."""

    def __init__(self, observe_frames: bool) -> None:
        self._signals: list[StreamFrameSignal] | None = [] if observe_frames else None
        self.guard_usage: Mapping[str, object] | None = None

    def drain_signals(self) -> list[StreamFrameSignal]:
        signals = self._signals
        self._signals = [] if signals is not None else None
        return signals if signals is not None else []

    def _record(self, frame: str, *, content: bool = False, tools: bool = False, chars: int = 0, finish: str | None = None, error: bool = False) -> str:
        if self._signals is not None:
            self._signals.append(StreamFrameSignal(content, tools, chars, finish, error))
        return frame


def normalized_text_fields(source: Mapping[str, object]) -> dict[str, object]:
    delta: dict[str, object] = {k: v for k in ("content", "reasoning_content") if isinstance(v := source.get(k), str)}
    if not delta.get("reasoning_content") and isinstance(source.get("reasoning"), str):
        delta["reasoning_content"] = source["reasoning"]
    return delta
