"""Unit and property tests for pure core.lossless_chunk_framing (P2-W1)."""

from __future__ import annotations

import hashlib
import json

from core.lossless_chunk_framing import (
    framing_nonce_for_text,
    iter_framed_ndjson_frames,
    unwrap_framed_chunk_text,
)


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


def test_framing_nonce_is_content_deterministic_for_cache_prefix() -> None:
    first = framing_nonce_for_text("same prompt")
    assert first == framing_nonce_for_text("same prompt")
    assert len(first) == 12 and all(c in "0123456789abcdef" for c in first)
    assert first != framing_nonce_for_text("different prompt")
    payload = "x" * 4000
    a = list(iter_framed_ndjson_frames(payload, safe_frame_bytes=1024, max_chunks=32, nonce=framing_nonce_for_text(payload), framing_enabled=True))
    b = list(iter_framed_ndjson_frames(payload, safe_frame_bytes=1024, max_chunks=32, nonce=framing_nonce_for_text(payload), framing_enabled=True))
    assert [f.ndjson_bytes for f in a] == [f.ndjson_bytes for f in b]


def test_unframed_default_matches_legacy_iter_ndjson_frames() -> None:
    payload = "abc" * 500
    frames = list(iter_framed_ndjson_frames(payload, safe_frame_bytes=1024, framing_enabled=False))
    rebuilt = "".join(json.loads(f.ndjson_bytes)["message"]["content"][0]["text"] for f in frames)
    assert rebuilt == payload
    assert "BUFFER_ONLY" not in json.loads(frames[0].ndjson_bytes)["message"]["content"][0]["text"]
