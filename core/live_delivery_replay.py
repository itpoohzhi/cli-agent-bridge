"""Префиксный guard переигрывания events одного текстового лейна (AD-005).

Чистый Zero-I/O модуль (M-MOD-I3): без `os`, `pathlib`, `subprocess`,
`logging` и любого другого I/O. Единственный владелец состояния —
экземпляр `LiveLaneReplayGuard` (M-MOD-I4).

Контракт живой доставки: бэкенд, отдавший текст лейна живьём (content или
reasoning), публикует тот же текст в `out['events']` для стадии доставки.
Стадия доставки обязана переиграть только непокрытую живым стримом часть —
иначе клиент видит ответ дважды (инцидент dsh-agy-content-leak). Зеркально,
молчаливое отсечение несовпадающего текста недопустимо: guard сверяет
ФАКТИЧЕСКИ доставленный префикс, а не только длину. Live-текст, не
являющийся префиксом события, не отрезается никогда (fail-open: возможен
дубль, исключена потеря); факт расхождения доступен вызывающему слою
счётчиком `mismatches` для журналирования.

Стоимость: конкатенация живых фрагментов кэшируется лениво и сбрасывается
только новыми `observe_live` (живая фаза идёт до доставки), сравнение —
сдвигом `startswith` без копирования хвоста на каждом событии.

Решение о применении принимает вызывающий слой: guard не знает ни имён
бэкендов, ни kind-значений — только фрагменты одного текстового лейна.
"""

from __future__ import annotations

from collections.abc import Sequence

__all__ = ("LiveLaneReplayGuard",)


class LiveLaneReplayGuard:
    """Сверяет replay-событие лейна с фактически доставленным живым префиксом.

    `observe_live` накапливает фрагменты, отданные клиенту живьём;
    `replay` возвращает остаток события для доставки: пустую строку, если
    событие полностью покрыто живым стримом; хвост — если событие продолжает
    живой префикс; событие целиком — если живой префикс не совпал (fail-open,
    потеря невозможна; счётчик `mismatches` фиксирует расхождение).
    """

    def __init__(self, *, live_pieces: Sequence[str] = ()) -> None:
        self._live_pieces: list[str] = list(live_pieces)
        self._live_len: int = sum(len(piece) for piece in self._live_pieces)
        self._joined: str | None = None
        self._consumed: int = 0
        self._mismatches: int = 0

    @property
    def live_chars(self) -> int:
        """Символы, фактически отданные живьём (для трассировки и лимитов)."""
        return self._live_len

    @property
    def mismatches(self) -> int:
        """Число replay-событий, не совпавших с живым префиксом (для журнала)."""
        return self._mismatches

    def observe_live(self, piece: str) -> None:
        """Зафиксировать фрагмент, успешно записанный клиенту живьём."""
        if not piece:
            return
        self._live_pieces.append(piece)
        self._live_len += len(piece)
        self._joined = None

    def _joined_live(self) -> str:
        """Ленивая конкатенация живых фрагментов (сбрасывается observe_live)."""
        if self._joined is None:
            self._joined = "".join(self._live_pieces)
        return self._joined

    def replay(self, value: str) -> str:
        """Остаток replay-события после снятия совпавшего живого префикса.

        Курсор общего префикса двигается кумулятивно по всем событиям лейна
        (несколько events одного kind сверяются с одной конкатенацией живых
        фрагментов). Несовпадение — fail-open: событие возвращается целиком,
        курсор не двигается, `mismatches` растёт.
        """
        if not self._live_pieces or self._consumed >= self._live_len or not value:
            return value
        joined = self._joined_live()
        remaining = self._live_len - self._consumed
        if len(value) <= remaining:
            # Событие не длиннее живого остатка: сверка сдвигом, без копий.
            if joined.startswith(value, self._consumed):
                self._consumed += len(value)
                return ""
        elif joined.startswith(value[:remaining], self._consumed):
            # Событие продолжает живой префикс: доставить только непокрытый хвост.
            self._consumed = self._live_len
            return value[remaining:]
        self._mismatches += 1
        return value
