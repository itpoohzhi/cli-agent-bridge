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


def _resume_section_eol(body: str, eol: str = "\r\n", sep: str | None = None) -> str:
    """Формирует блок восстановления с заданными переводами строк."""
    end_sep = sep if sep is not None else eol + eol
    return f"# Resuming from a compaction{eol}{_PHRASE}{eol}{body}{end_sep}"


def _split_crlf_boundary(text: str) -> list[str]:
    """Разбивает текст на чанки ровно по границе между CR и LF."""
    chunks: list[str] = []
    start = 0
    for idx, ch in enumerate(text):
        if ch == "\r":
            chunks.append(text[start : idx + 1])
            start = idx + 1
    if start < len(text):
        chunks.append(text[start:])
    return chunks


def test_strips_bare_resume_section_crlf_and_mixed() -> None:
    """Удаляет блок восстановления с CRLF и смешанными разделителями абзацев."""
    section = _resume_section_eol("1. Авторизовать чистую f", "\r\n")
    result = strip_compaction_artifacts(f"до\r\n{section}после")
    assert result.text == "до\r\n\r\nпосле"
    assert result.stripped_blocks == 1
    assert result.stripped_chars == len(section) - 4

    truncated = section.removesuffix("\r\n\r\n")
    assert strip_compaction_artifacts(truncated).text == ""
    assert strip_compaction_artifacts(f"{truncated}\r\n").text == ""
    assert strip_compaction_artifacts(f"{truncated}\r").text == ""

    mixed_crlf_lf = _resume_section_eol("body", "\r\n", "\r\n\n")
    res_mixed_a = strip_compaction_artifacts(f"до\r\n{mixed_crlf_lf}после")
    assert res_mixed_a.text == "до\r\n\r\nпосле"
    assert res_mixed_a.stripped_blocks == 1

    mixed_lf_crlf = _resume_section_eol("body", "\n", "\n\r\n")
    res_mixed_b = strip_compaction_artifacts(f"до\n{mixed_lf_crlf}после")
    assert res_mixed_b.text == "до\n\nпосле"
    assert res_mixed_b.stripped_blocks == 1


def test_crlf_split_across_chunk_boundary() -> None:
    """Корректно обрабатывает чанкование ровно по границе CR | LF."""
    section = _resume_section_eol("1. Авторизовать чистую f", "\r\n")
    text = (
        "до\r\n"
        f"{section}"
        "обычный текст\rс одиночным CR\r\n"
        "# Resuming from a compaction\r\nбез фразы\r\n"
        "конец\r"
    )
    chunks = _split_crlf_boundary(text)
    assert any(chunk.endswith("\r") for chunk in chunks)
    _assert_chunk_invariant(text, chunks)
    _assert_chunk_invariant(text, _fixed_chunks(text, 1))
    result = strip_compaction_artifacts(text)
    assert result.text == (
        "до\r\n\r\n"
        "обычный текст\rс одиночным CR\r\n"
        "# Resuming from a compaction\r\nбез фразы\r\n"
        "конец\r"
    )
    assert result.stripped_blocks == 1


def test_preserves_fenced_code_with_crlf() -> None:
    """Не изменяет содержимое fenced-блока с переводами строк CRLF."""
    text = (
        "```text\r\n"
        "[Compaction checkpoint Antigravity: keep [nested]]\r\n"
        "# Resuming from a compaction\r\n"
        f"{_PHRASE}\r\n"
        "\r\n\r\n\r\n"
        "```"
    )
    result = strip_compaction_artifacts(text)
    assert result.text == text
    assert result.stripped_blocks == 0
    assert result.stripped_chars == 0
    _assert_chunk_invariant(text, _split_crlf_boundary(text))


def test_strips_checkpoint_on_crlf_lines() -> None:
    """Удаляет маркер checkpoint на строках с CRLF и нормализует пустые строки."""
    artifact = (
        "[Compaction checkpoint Antigravity: # Resuming from a compaction\r\n"
        "1. Авторизовать [чистую f]]"
    )
    text = f"before\r\n\r\n\r\n{artifact}\r\n\r\n\r\nafter"
    result = strip_compaction_artifacts(text)
    assert result.text == "before\r\n\r\nafter"
    assert result.stripped_blocks == 1
    assert result.stripped_chars == len(artifact)
    _assert_chunk_invariant(text, _split_crlf_boundary(text))


def test_flush_emits_pending_normal_prefix_and_accounts_resume_nl() -> None:
    """Проверяет flush буфера префикса и учёт усечённого resume-блока."""
    assert strip_compaction_artifacts("hello [Comp").text == "hello [Comp"
    assert strip_compaction_artifacts("hello # Res").text == "hello # Res"
    truncated = f"# Resuming from a compaction\r\n{_PHRASE}\r\nbody\r\n"
    result = strip_compaction_artifacts(truncated)
    assert result.text == ""
    assert result.stripped_blocks == 1
    assert result.stripped_chars == len(truncated)


def test_sse_stream_session_filters_compaction_and_flushes_prefix() -> None:
    """Фильтрует compaction в SSE-сессии и довыдаёт хвостовой префикс."""
    import sys
    from pathlib import Path

    bridge_dir = str(Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge")
    if bridge_dir not in sys.path:
        sys.path.insert(0, bridge_dir)
    from agy_runtime.sse_stream_helpers import (
        CommitState,
        EmissionState,
        SseStreamSession,
    )
    from tests import test_agy_progressive_commit as fixtures

    wire: list[str] = []
    logs: list[object] = []
    session = SseStreamSession(
        fixtures._handler(wire, None),
        {"model": "m"},
        (lambda _n, d=False: True, logs.append),
    )
    assert session.on_text("[Compaction checkpoint Antigravity: secret]") is True
    assert wire == []
    assert session.emission_state == EmissionState.NONE
    assert session.on_text("ok\n# Res") is True
    assert "ok" in "".join(wire)
    assert "# Res" not in "".join(wire)
    assert session.on_reasoning("thought") is True
    assert session.flush_compaction_guard() is True
    assert session.flush_compaction_guard() is True
    assert session.emitted_stream_text == "ok\n# Res"
    assert session.emitted_reasoning_text == "thought"
    assert session.emission_state in (EmissionState.CONTENT, EmissionState.REASONING)
    assert session.commit_state == CommitState.PUBLISHED
    joined = "".join(wire)
    assert "secret" not in joined
    assert "# Res" in joined
    guard = CompactionOutputGuard()
    assert guard.feed("[1] x") == "[1] x"
    session.on_text("\n")
    session.on_text("# Res")
    before = len(wire)
    session.disconnected = True
    assert session.flush_compaction_guard() is False
    assert len(wire) == before


def test_flush_resets_pending_cr() -> None:
    """После flush сброшенный _pending_cr не склеивается со следующим LF."""
    guard = CompactionOutputGuard()
    assert guard.feed("a\r") == "a"
    assert guard.flush() == "\r"
    assert guard.feed("\nb") == "\nb"
