"""Чистая фильтрация строк протокола BUFFER_ONLY из потока reasoning."""
from __future__ import annotations

import re
from collections.abc import Collection

_HEADERS = (
    ("ACK [CHUNK] ", " nonce="),
    ("ACK [CHUNK] ", " (nonce="),
    ("ACK _CHUNK ", " nonce="),
    ("ACK _CHUNK ", " (nonce="),
    ("ACK CHUNK ", " nonce="),
    ("ACK CHUNK ", " (nonce="),
    ("ACK_CHUNK ", " nonce="),
    ("ACK_CHUNK ", " (nonce="),
    ("ACK ", " nonce="),
    ("ACK ", " (nonce="),
    ("[BRIDGE_CHUNK ", " BUFFER_ONLY nonce="),
)
_NONCE = r"[A-Za-z0-9_-]+"


def _literal_pattern(literal: str) -> str:
    return re.escape(literal).replace(r"\ ", r"[ \t]+")


def _prefixes(literal: str) -> str:
    return "(?:" + "|".join(_literal_pattern(literal[:i]) for i in range(len(literal) + 1)) + ")"


_SERVICE = re.compile(
    "(?:" + "|".join(
        _literal_pattern(head) + r"[0-9]+/[0-9]+" + _literal_pattern(tail)
        for head, tail in _HEADERS
    ) + ")(?P<nonce>" + _NONCE + ")", re.IGNORECASE
)
_PENDING = re.compile("(?:" + "|".join(
    _prefixes(head) + "|" + _literal_pattern(head)
    + r"[0-9]+(?:/[0-9]*(?:" + _prefixes(tail)
    + "|" + _literal_pattern(tail) + _NONCE + r"?)?)?"
    for head, tail in _HEADERS
) + ")", re.IGNORECASE)


class AckChunkReasoningFilter:
    """Один поток: удерживается только ещё не различимый заголовок строки.

    Обычная строка выдаётся сразу после несовпадения с грамматикой заголовка.
    Служебная строка удаляется целиком, включая её перевод строки. При заданных
    active_nonces требуется полное совпадение nonce, иначе достаточно строгого
    заголовка ACK N/M nonce= или BRIDGE_CHUNK N/M BUFFER_ONLY nonce=.
    finish() обязателен для выдачи незавершённого обычного заголовка в конце.
    """

    def __init__(self, active_nonces: Collection[str] | None = None) -> None:
        self._nonces: frozenset[str] | None = None if active_nonces is None else frozenset(active_nonces)
        self._pending: str = ""
        self._mode: str = "pending"

    def _classify(self, final: bool) -> str:
        match = _SERVICE.match(self._pending)
        if match is not None:
            if self._nonces is None:
                return "drop"
            nonce = match["nonce"]
            if final or match.end() < len(self._pending):
                return "drop" if nonce in self._nonces else "pass"
            return "pending" if any(n.startswith(nonce) for n in self._nonces) else "pass"
        if not final and _PENDING.fullmatch(self._pending) is not None:
            return "pending"
        return "pass"

    def feed(self, text: str) -> str:
        """Принять очередную дельту; возвращаемый текст уже безопасен для эмиссии."""
        out: list[str] = []
        for part in text.splitlines(keepends=True):
            ended = part.endswith("\n")
            if self._mode == "pending":
                self._pending += part
                self._mode = self._classify(ended)
                if self._mode == "pass":
                    out.append(self._pending)
                if self._mode != "pending":
                    self._pending = ""
            elif self._mode == "pass":
                out.append(part)
            if ended:
                self._pending, self._mode = "", "pending"
        return "".join(out)

    def finish(self) -> str:
        """Завершить поток без потери обычного незаконченного текста."""
        out = self._pending if self._classify(True) == "pass" else ""
        self._pending, self._mode = "", "pending"
        return out


def filter_ack_chunk_reasoning(
    text: str, active_nonces: Collection[str] | None = None, *, final: bool = True
) -> str:
    """Отфильтровать полный текст; final=False возвращает безопасный префикс снимка.

    Нефинальный снимок должен быть накопительным: следующий вызов снова получает
    весь текст шага. Для инкрементальных дельт используется stateful-класс выше.
    """
    stream = AckChunkReasoningFilter(active_nonces)
    out = stream.feed(text)
    return out + stream.finish() if final else out
