"""Проверки fail-closed ограничения полного резидентного NDJSON-кадра."""

from __future__ import annotations

import json

import pytest

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.resident_identity import ResidentRequestError

_SECRET = "SECRET_RESIDENT_999"


def _sized_prompt(driver: AgyStreamJsonDriver, frame_bytes: int) -> str:
    overhead = len(driver.encode_turn(""))
    return _SECRET + "x" * (frame_bytes - overhead - len(_SECRET))


@pytest.mark.parametrize("prompt", ["", "hello", 'Привет\n"мир"\\'])
async def test_small_frame_preserves_ndjson(prompt: str) -> None:
    """Допустимый кадр сохраняет текст и ровно один разделитель строк."""
    frame = AgyStreamJsonDriver().encode_turn(prompt)
    assert len(frame) <= HARD_FRAME_CLAMP_BYTES
    assert frame.endswith(b"\n")
    assert frame.count(b"\n") == 1
    assert json.loads(frame) == {
        "type": "user",
        "event": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
    }


async def test_exact_frame_limit_is_allowed() -> None:
    """Граница включает завершающий перевод строки и допускается без усечения."""
    driver = AgyStreamJsonDriver()
    prompt = _sized_prompt(driver, HARD_FRAME_CLAMP_BYTES)
    frame = driver.encode_turn(prompt)
    assert len(frame) == HARD_FRAME_CLAMP_BYTES
    assert frame.endswith(b"\n")
    assert json.loads(frame)["message"]["content"][0]["text"] == prompt


@pytest.mark.parametrize("frame_bytes", [HARD_FRAME_CLAMP_BYTES + 1, 120_001])
async def test_oversized_frame_fails_closed_without_secret(frame_bytes: int) -> None:
    """Любое превышение даёт канонический 413 без исходного текста."""
    driver = AgyStreamJsonDriver()
    prompt = _sized_prompt(driver, frame_bytes)
    with pytest.raises(ResidentRequestError) as caught:
        driver.encode_turn(prompt)
    exc = caught.value
    assert exc.http_status == 413
    assert exc.code == "context_length_exceeded"
    assert "Prompt is too long: exceeds the context window" in str(exc)
    assert _SECRET not in str(exc)
    assert str(exc) == (
        "Prompt is too long: exceeds the context window: resident single-line stdin "
        f"frame ({frame_bytes} B) exceeds HARD_FRAME_CLAMP_BYTES ({HARD_FRAME_CLAMP_BYTES} B)"
    )


async def test_context_metadata_counts_toward_frame_limit() -> None:
    """Метаданные контекста входят в проверяемый размер сериализованного кадра."""
    with pytest.raises(ResidentRequestError) as caught:
        AgyStreamJsonDriver().encode_turn("small", {"session_id": "x" * HARD_FRAME_CLAMP_BYTES})
    assert caught.value.http_status == 413
    assert caught.value.code == "context_length_exceeded"
