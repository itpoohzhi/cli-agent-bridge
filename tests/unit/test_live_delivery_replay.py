"""Guard переигрывания events против живого префикса (core/live_delivery_replay.py).

Независимые от Handler тесты контракта стадии доставки (Совет R2, seat 3):
сверка фактического доставленного префикса, а не только длины; fail-open
на расхождении — дубль возможен, потеря исключена.
"""

from __future__ import annotations

from core.live_delivery_replay import LiveLaneReplayGuard


def test_full_live_coverage_skips_replay_entirely() -> None:
    guard = LiveLaneReplayGuard()
    for piece in ("Ответ ", "готов.", " Хвост."):
        guard.observe_live(piece)
    assert guard.replay("Ответ готов. Хвост.") == ""


def test_event_continuing_live_prefix_delivers_only_tail() -> None:
    guard = LiveLaneReplayGuard(live_pieces=["abc"])
    assert guard.replay("abcdef") == "def"


def test_multiple_events_share_cumulative_prefix_cursor() -> None:
    guard = LiveLaneReplayGuard(live_pieces=["A", "B"])
    assert guard.replay("A") == ""
    assert guard.replay("B") == ""
    assert guard.replay("B") == "B"  # курсор исчерпан: третий event не покрыт живым


def test_divergent_live_prefix_is_never_cut_fail_open() -> None:
    guard = LiveLaneReplayGuard(live_pieces=["XYZ"])
    assert guard.replay("ABC") == "ABC"  # расхождение: событие целиком, без потери


def test_partial_overlap_within_single_event_keeps_remainder() -> None:
    guard = LiveLaneReplayGuard(live_pieces=["ab"])
    assert guard.replay("abc") == "c"


def test_no_live_observation_replays_whole_event() -> None:
    guard = LiveLaneReplayGuard()
    assert guard.replay("любой текст") == "любой текст"


def test_empty_pieces_are_ignored() -> None:
    guard = LiveLaneReplayGuard()
    guard.observe_live("")
    assert guard.live_chars == 0
    assert guard.replay("текст") == "текст"


def test_live_longer_than_event_consumes_cursor_partially() -> None:
    guard = LiveLaneReplayGuard(live_pieces=["abcdef"])
    assert guard.replay("abc") == ""
    assert guard.replay("def") == ""
    assert guard.replay("def") == "def"


def test_divergence_does_not_advance_cursor() -> None:
    guard = LiveLaneReplayGuard(live_pieces=["XYZ"])
    assert guard.replay("ABC") == "ABC"
    assert guard.replay("XYZ") == ""  # курсор не двигался: совпавший префикс всё ещё снят


def test_mismatch_counter_exposes_divergence_for_caller_logging() -> None:
    """Совет R3: расхождение наблюдаемо — счётчик для журнала вызывающего слоя.

    Расхождением считается только несовпадение с НЕизрасходованным живым
    префиксом; события за пределами исчерпанного live — штатная доставка.
    """
    guard = LiveLaneReplayGuard(live_pieces=["abcdef"])
    assert guard.replay("abc") == ""
    assert guard.mismatches == 0
    assert guard.replay("XYZ") == "XYZ"
    assert guard.mismatches == 1
    assert guard.replay("QWE") == "QWE"
    assert guard.mismatches == 2
    assert guard.replay("def") == ""  # курсор не двигался: совпавший префикс всё ещё снят
    assert guard.mismatches == 2
    assert guard.replay("extra") == "extra"  # live исчерпан: штатная доставка, не расхождение
    assert guard.mismatches == 2


def test_scale_many_live_pieces_single_replay_event() -> None:
    """Совет R3: конкатенация кэшируется лениво — масштаб не ломает контракт.

    2000 живых фрагментов и replay одним событием: полное покрытие без
    повторных склеек на каждый вызов (кэш сбрасывается только observe_live).
    """
    pieces = [f"{index:04d}-" for index in range(2000)]
    guard = LiveLaneReplayGuard()
    for piece in pieces:
        guard.observe_live(piece)
    assert guard.replay("".join(pieces)) == ""
    assert guard.mismatches == 0
