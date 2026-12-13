"""Потоковая защита от служебных блоков компакции Antigravity."""

from __future__ import annotations

from dataclasses import dataclass

_FENCE = "```"
_CHECKPOINT = "[Compaction checkpoint Antigravity:"
_RESUME_HEADER = "# Resuming from a compaction"
_RESUME_PHRASE = (
    "You are continuing work on the task described above, "
    "but you have lost access to the full conversation history"
)
_RESUME_PREFIXES = (
    f"{_RESUME_HEADER}\n{_RESUME_PHRASE}",
    f"{_RESUME_HEADER}\r\n{_RESUME_PHRASE}",
)
_NEWLINES = ("\n", "\r\n")
_NORMAL = "normal"
_FENCED = "fenced"
_CHECKPOINT_MODE = "checkpoint"
_RESUME_MODE = "resume"


@dataclass(frozen=True)
class CompactionStripResult:
    text: str
    stripped_blocks: int
    stripped_chars: int


class CompactionOutputGuard:
    """Инкрементально удаляет блоки компакции вне fenced-кода."""

    def __init__(self) -> None:
        self._mode = _NORMAL
        self._prefix = ""
        self._depth = 0
        self._resume_nl = ""
        self._pending_cr = False
        self._newlines = 0
        self._stripped_blocks = 0
        self._stripped_chars = 0
        self._line_start = True
        self._out: list[str] = []

    @property
    def stripped_blocks(self) -> int:
        return self._stripped_blocks

    @property
    def stripped_chars(self) -> int:
        return self._stripped_chars

    def feed(self, delta: str) -> str:
        """Обрабатывает очередной фрагмент и возвращает готовый текст."""
        for ch in delta:
            if self._pending_cr:
                self._pending_cr = False
                if ch == "\n":
                    self._step("\r\n")
                    continue
                self._step("\r")
            if ch == "\r":
                self._pending_cr = True
                continue
            self._step(ch)
        return self._drain()

    def flush(self) -> str:
        """Завершает обработку и возвращает отложенный обычный текст."""
        if self._pending_cr:
            self._pending_cr = False
            self._step("\r")
        if self._mode == _NORMAL:
            self._emit_text(self._prefix)
        elif self._mode == _FENCED:
            self._emit_raw(self._prefix)
        elif self._mode == _RESUME_MODE and self._resume_nl:
            self._stripped_chars += len(self._resume_nl)
        self._prefix = ""
        self._depth = 0
        self._mode = _NORMAL
        self._resume_nl = ""
        return self._drain()

    def _step(self, tok: str) -> None:
        """Выполняет один шаг автомата для символа или перевода строки."""
        self._dispatch(tok)
        self._line_start = tok in _NEWLINES

    def _dispatch(self, tok: str) -> None:
        if self._mode == _NORMAL:
            self._process_normal(tok)
        elif self._mode == _FENCED:
            self._process_fenced(tok)
        elif self._mode == _CHECKPOINT_MODE:
            self._process_checkpoint(tok)
        else:
            self._process_resume(tok)

    def _process_normal(self, tok: str) -> None:
        if self._prefix:
            self._process_prefix(tok)
            return
        if tok == "`":
            self._prefix = tok
        elif tok == "[":
            self._prefix = tok
        elif tok == "#" and self._line_start:
            self._prefix = tok
        else:
            self._emit_token(tok)

    def _process_prefix(self, tok: str) -> None:
        candidate = self._prefix + tok
        if _FENCE.startswith(candidate):
            self._prefix = candidate
            if candidate == _FENCE:
                self._prefix = ""
                self._emit_raw(_FENCE)
                self._mode = _FENCED
            return
        if _CHECKPOINT.startswith(candidate):
            self._prefix = candidate
            if candidate == _CHECKPOINT:
                self._prefix = ""
                self._stripped_blocks += 1
                self._stripped_chars += len(candidate)
                self._depth = 1
                self._mode = _CHECKPOINT_MODE
            return
        if tok != "\r" and any(p.startswith(candidate) for p in _RESUME_PREFIXES):
            self._prefix = candidate
            if candidate in _RESUME_PREFIXES:
                self._prefix = ""
                self._stripped_blocks += 1
                self._stripped_chars += len(candidate)
                self._mode = _RESUME_MODE
                self._resume_nl = ""
            return
        prefix = self._prefix
        self._prefix = ""
        self._emit_text(prefix)
        self._line_start = prefix.endswith("\n")
        self._process_normal(tok)

    def _process_fenced(self, tok: str) -> None:
        if tok == "`":
            self._prefix += tok
            if self._prefix == _FENCE:
                self._emit_raw(_FENCE)
                self._prefix = ""
                self._mode = _NORMAL
            return
        self._emit_raw(self._prefix)
        self._prefix = ""
        self._emit_raw(tok)

    def _process_checkpoint(self, tok: str) -> None:
        self._stripped_chars += len(tok)
        if tok == "[":
            self._depth += 1
        elif tok == "]":
            self._depth -= 1
            if self._depth == 0:
                self._mode = _NORMAL

    def _process_resume(self, tok: str) -> None:
        if self._resume_nl:
            if tok in _NEWLINES:
                first_nl = self._resume_nl
                self._resume_nl = ""
                self._mode = _NORMAL
                self._emit_token(first_nl)
                self._emit_token(tok)
            else:
                self._stripped_chars += len(self._resume_nl) + len(tok)
                self._resume_nl = ""
            return
        if tok in _NEWLINES:
            self._resume_nl = tok
        else:
            self._stripped_chars += len(tok)

    def _emit_token(self, tok: str) -> None:
        """Добавляет токен в буфер, ограничивая серию переводов строк двумя."""
        if tok in _NEWLINES:
            self._newlines += 1
            if self._newlines <= 2:
                self._out.append(tok)
        else:
            self._newlines = 0
            self._out.append(tok)

    def _emit_text(self, text: str) -> None:
        """Отправляет буферизованный фрагмент с учётом CRLF-токенов."""
        index = 0
        length = len(text)
        while index < length:
            if text.startswith("\r\n", index):
                self._emit_token("\r\n")
                index += 2
            else:
                self._emit_token(text[index])
                index += 1

    def _emit_raw(self, text: str) -> None:
        if text:
            self._out.append(text)
        self._newlines = 0

    def _drain(self) -> str:
        text = "".join(self._out)
        self._out.clear()
        return text


def strip_compaction_artifacts(text: str) -> CompactionStripResult:
    """Удаляет блоки компакции и нормализует внешние переводы строк."""
    guard = CompactionOutputGuard()
    stripped = guard.feed(text) + guard.flush()
    return CompactionStripResult(
        text=stripped,
        stripped_blocks=guard.stripped_blocks,
        stripped_chars=guard.stripped_chars,
    )
