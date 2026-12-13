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
_RESUME_PREFIX = f"{_RESUME_HEADER}\n{_RESUME_PHRASE}"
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
        self._resume_nl = False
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
            self._dispatch(ch)
            self._line_start = ch == "\n"
        return self._drain()

    def flush(self) -> str:
        """Завершает обработку и возвращает отложенный обычный текст."""
        if self._mode == _NORMAL:
            self._emit(self._prefix)
        elif self._mode == _FENCED:
            self._emit_raw(self._prefix)
        elif self._mode == _RESUME_MODE and self._resume_nl:
            self._stripped_chars += 1
        self._prefix = ""
        self._mode = _NORMAL
        self._resume_nl = False
        return self._drain()

    def _dispatch(self, ch: str) -> None:
        if self._mode == _NORMAL:
            self._process_normal(ch)
        elif self._mode == _FENCED:
            self._process_fenced(ch)
        elif self._mode == _CHECKPOINT_MODE:
            self._process_checkpoint(ch)
        else:
            self._process_resume(ch)

    def _process_normal(self, ch: str) -> None:
        if self._prefix:
            self._process_prefix(ch)
            return
        if ch == "`":
            self._prefix = ch
        elif ch == "[":
            self._prefix = ch
        elif ch == "#" and self._line_start:
            self._prefix = ch
        else:
            self._emit(ch)

    def _process_prefix(self, ch: str) -> None:
        candidate = self._prefix + ch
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
        if _RESUME_PREFIX.startswith(candidate):
            self._prefix = candidate
            if candidate == _RESUME_PREFIX:
                self._prefix = ""
                self._stripped_blocks += 1
                self._stripped_chars += len(candidate)
                self._mode = _RESUME_MODE
                self._resume_nl = False
            return
        prefix = self._prefix
        self._prefix = ""
        self._emit(prefix)
        self._line_start = prefix[-1] == "\n"
        self._process_normal(ch)

    def _process_fenced(self, ch: str) -> None:
        if ch == "`":
            self._prefix += ch
            if self._prefix == _FENCE:
                self._emit_raw(_FENCE)
                self._prefix = ""
                self._mode = _NORMAL
            return
        self._emit_raw(self._prefix)
        self._prefix = ""
        self._emit_raw(ch)

    def _process_checkpoint(self, ch: str) -> None:
        self._stripped_chars += 1
        if ch == "[":
            self._depth += 1
        elif ch == "]":
            self._depth -= 1
            if self._depth == 0:
                self._mode = _NORMAL

    def _process_resume(self, ch: str) -> None:
        if self._resume_nl:
            if ch == "\n":
                self._resume_nl = False
                self._mode = _NORMAL
                self._emit("\n\n")
            else:
                self._stripped_chars += 2
                self._resume_nl = False
            return
        if ch == "\n":
            self._resume_nl = True
        else:
            self._stripped_chars += 1

    def _emit(self, text: str) -> None:
        for ch in text:
            if ch == "\n":
                self._newlines += 1
                if self._newlines <= 2:
                    self._out.append(ch)
            else:
                self._newlines = 0
                self._out.append(ch)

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
