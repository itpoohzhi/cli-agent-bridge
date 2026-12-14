"""Unit and property tests for pure core.lossless_chunk_framing (P2-W1)."""

from __future__ import annotations

import hashlib
import json

import pytest

from core.lossless_chunk_framing import iter_framed_ndjson_frames, unwrap_framed_chunk_text
from core.lossless_chunker import ChunkLimitExceededError


@pytest.mark.parametrize("tool_emulation", [False, True])
@pytest.mark.parametrize("unit,repeats", [("x", 1_440_000), ('x' * 100 + 'я\n"\\', 13_333)])
def test_boundary_seventeenth_chunk_is_typed(tool_emulation: bool, unit: str, repeats: int) -> None:
    with pytest.raises(ChunkLimitExceededError, match="framed chunk count 17") as caught:
        list(iter_framed_ndjson_frames(
            unit * repeats, safe_frame_bytes=90112, max_chunks=16,
            framing_enabled=True, tool_emulation=tool_emulation,
        ))
    assert isinstance(caught.value, ValueError)
    assert (caught.value.estimated_chunks, caught.value.max_chunks) == (17, 16)


@pytest.mark.parametrize("tool_emulation", [False, True])
def test_framed_count_matches_escaped_unicode_frames(tool_emulation: bool) -> None:
    from core.lossless_chunk_framing import count_framed_chunks

    payload = 'я🙂\n"\\\x00' * 1000
    options = dict(safe_frame_bytes=2048, max_chunks=32, nonce="00000000",
                   tool_emulation=tool_emulation)
    frames = list(iter_framed_ndjson_frames(payload, framing_enabled=True, **options))
    assert count_framed_chunks(payload, **options) == len(frames)
    assert all(len(frame.ndjson_bytes) <= 2048 for frame in frames)


def test_framed_roundtrip_cyrillic_escapes_and_markers() -> None:
    payload = ('Кириллица "quoted"\n\\slash <<<CHUNK_DATA>>> <<<END_CHUNK_DATA>>> 🚀\n' * 80) + "[END]"
    frames = list(
        iter_framed_ndjson_frames(
            payload,
            safe_frame_bytes=1024,
            max_chunks=32,
            epoch=7,
            nonce="n-42",
            framing_enabled=True,
        )
    )
    assert len(frames) > 1
    assert all(len(f.ndjson_bytes) <= 1024 for f in frames)
    assert all(f.is_synthetic for f in frames[:-1])
    assert not frames[-1].is_synthetic

    rebuilt_parts = []
    for f in frames:
        decoded = json.loads(f.ndjson_bytes.decode("utf-8"))["message"]["content"][0]["text"]
        rebuilt_parts.append(unwrap_framed_chunk_text(decoded))
    rebuilt = "".join(rebuilt_parts)
    assert rebuilt == payload
    assert hashlib.sha256(rebuilt.encode("utf-8")).hexdigest() == hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()


def test_unframed_default_matches_legacy_iter_ndjson_frames() -> None:
    payload = "abc" * 500
    frames = list(iter_framed_ndjson_frames(payload, safe_frame_bytes=1024, framing_enabled=False))
    rebuilt = "".join(json.loads(f.ndjson_bytes)["message"]["content"][0]["text"] for f in frames)
    assert rebuilt == payload
    assert "BUFFER_ONLY" not in json.loads(frames[0].ndjson_bytes)["message"]["content"][0]["text"]
