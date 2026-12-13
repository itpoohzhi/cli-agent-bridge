"""Тесты потокового удаления блоков компакции."""

from __future__ import annotations

import random

import pytest

from core.compaction_output_guard import (
    CompactionOutputGuard,
    strip_compaction_artifacts,
)

_PHRASE = (
    "You are continuing work on the task described above, "
    "but you have lost access to the full conversation history"
)


def _resume_section(body: str) -> str:
    return (
        "# Resuming from a compaction\n"
        f"{_PHRASE}\n"
        f"{body}\n\n"
    )


def _fixed_chunks(text: str, size: int) -> list[str]:
    return [text[index : index + size] for index in range(0, len(text), size)]


def _seeded_chunks(text: str) -> list[str]:
    rng = random.Random(42)
    chunks: list[str] = []
    position = 0
    while position < len(text):
        size = rng.randint(1, 23)
        chunks.append(text[position : position + size])
        position += size
    return chunks


def _chunks_for(text: str, mode: str) -> list[str]:
    if mode == "whole":
        return [text]
    if mode == "seeded":
        return _seeded_chunks(text)
    return _fixed_chunks(text, int(mode))


def _assert_chunk_invariant(text: str, chunks: list[str]) -> None:
    guard = CompactionOutputGuard()
    actual = "".join(guard.feed(chunk) for chunk in chunks) + guard.flush()
    expected = strip_compaction_artifacts(text)
    assert actual == expected.text
    assert guard.stripped_blocks == expected.stripped_blocks
    assert guard.stripped_chars == expected.stripped_chars


def test_strips_checkpoint_with_nested_brackets() -> None:
    artifact = (
        "[Compaction checkpoint Antigravity: # Resuming from a compaction "
        "1. Авторизовать [чистую f]]"
    )
    result = strip_compaction_artifacts(f"before\n\n\n{artifact}\n\n\nafter")
    assert result.text == "before\n\nafter"
    assert result.stripped_blocks == 1
    assert result.stripped_chars == len(artifact)


def test_strips_truncated_checkpoint_to_eof() -> None:
    artifact = "[Compaction checkpoint Antigravity: truncated [nested"
    result = strip_compaction_artifacts(f"before\n{artifact}")
    assert result.text == "before\n"
    assert result.stripped_blocks == 1
    assert result.stripped_chars == len(artifact)


def test_strips_bare_resume_section() -> None:
    section = _resume_section("1. Авторизовать чистую f")
    result = strip_compaction_artifacts(f"до\n{section}после")
    assert result.text == "до\n\nпосле"
    assert result.stripped_blocks == 1
    assert result.stripped_chars == len(section) - 2

    truncated = section.removesuffix("\n\n")
    assert strip_compaction_artifacts(truncated).text == ""


def test_preserves_fenced_code() -> None:
    text = (
        "```text\n"
        "[Compaction checkpoint Antigravity: keep [nested]]\n"
        "# Resuming from a compaction\n"
        f"{_PHRASE}\n"
        "\n\n\n"
        "```"
    )
    result = strip_compaction_artifacts(text)
    assert result.text == text
    assert result.stripped_blocks == 0
    assert result.stripped_chars == 0


def test_preserves_ordinary_text_and_unconfirmed_resume() -> None:
    text = (
        "ordinary [brackets] and `inline`\n"
        "# Resuming from a compaction\n"
        "без характерной фразы\n\n"
        "tail"
    )
    result = strip_compaction_artifacts(text)
    assert result.text == text
    assert result.stripped_blocks == 0
    assert result.stripped_chars == 0


@pytest.mark.parametrize("mode", ["1", "7", "17", "whole", "seeded"])
def test_guard_is_chunk_invariant(mode: str) -> None:
    text = (
        "intro\n\n\n"
        "[Compaction checkpoint Antigravity: outer [inner] tail]\n"
        "```text\n"
        "[Compaction checkpoint Antigravity: keep]\n"
        "\n\n\n"
        "```\n"
        f"{_resume_section('1. Авторизовать чистую f')}"
        "tail"
    )
    _assert_chunk_invariant(text, _chunks_for(text, mode))
