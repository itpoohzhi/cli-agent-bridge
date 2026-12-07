"""Тонкий выбор OpenAI-протокола поверх корпоративного GoPro-транспорта."""

from __future__ import annotations

from collections.abc import Mapping
from typing import final, override

from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from core.gopro_codec_openai import build_gopro_openai_request


@final
class GigaChatGoProOpenAIAdapter(GigaChatGoProAdapter):
    """Переиспользует сессии, Bearer auth и безопасный HTTPS базового адаптера."""

    kind: str = "gigachat_gopro_openai"

    @override
    def _chat_path(self) -> str:
        return self._gopro_limits.openai_chat_path

    @override
    def _build_payload(
        self, sanitized_body: Mapping[str, object], upstream: str, max_tokens: int, safe_in: int,
    ) -> bytes:
        return build_gopro_openai_request(
            sanitized_body, upstream, max_tokens, self._gopro_limits, safe_input_tokens=safe_in,
        )
