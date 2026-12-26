from __future__ import annotations

# Pure Zero-I/O оценка JSON-длины атомов и учёт единого бюджета повторов DAG.
from dataclasses import dataclass, field
from typing import cast

from core.agy_capacity_guard import DEFAULT_RAW_MAX_CHARS, _RAW_WINDOW_FACTOR

RESUME_JSON_MAX_SHARED_CHARS = DEFAULT_RAW_MAX_CHARS
# Фактическая граница: total <= max(unique + RESUME_JSON_MAX_SHARED_CHARS, 4 * unique);
# линейный JSON (msgs20k_py=1.28, pairs5k_py=2.04) проходит при ratio <= 3.
_DEFAULT_MAX_SHARED_RATIO = _RAW_WINDOW_FACTOR - 1
_INT_LOG10_2_NUM, _INT_LOG10_2_DEN, _INT_SIGN_ROUND_PAD = 302, 1000, 3  # log10(2) < 302/1000; +3 sign/rounding.
_FLOAT_MAX_REPR_LEN = 24  # IEEE-754 double round-trip repr max chars.
_SMALL_INT_MIN, _SMALL_INT_MAX = -5, 256  # CPython small-int singleton cache.
_LATIN1_MAX_ORD = 256  # CPython single-char latin-1 singleton table.
__all__ = (
    "RESUME_JSON_MAX_SHARED_CHARS",
    "AtomBudgetState",
    "charge_atom",
    "charge_container_repeat",
    "exceeds_absolute_budget",
    "exceeds_final_budget",
    "primitive_json_len",
)


@dataclass(slots=True)
class AtomBudgetState:
    """Общее состояние размеров и повторов атомов/контейнеров для одного обхода."""

    max_expanded_chars: int | None
    max_shared_chars: int | None
    unique_chars: int = 0
    shared_chars: int = 0
    atom_lens: dict[int, int] = field(default_factory=dict)
    seen_atoms: set[int] = field(default_factory=set)


def _str_json_len(text: str) -> int:
    if text.isprintable():
        return len(text) + 2 + text.count('"') + text.count("\\")
    return len(text) + 2 + sum(5 if ord(c) < 32 else (1 if c in '"\\' else 0) for c in text)


def primitive_json_len(value: object) -> int:
    """Консервативная верхняя оценка длины точного JSON-атома (ensure_ascii=False)."""
    t = type(value)
    if value is None or t is bool:
        return 5 if value is False else 4
    if t is int:
        return (abs(cast("int", value)).bit_length() * _INT_LOG10_2_NUM) // _INT_LOG10_2_DEN + _INT_SIGN_ROUND_PAD
    return _FLOAT_MAX_REPR_LEN if t is float else _str_json_len(cast("str", value))


def _is_cpython_singleton(value: object) -> bool:
    t = type(value)
    if value is None or t is bool:
        return True
    if t is int:
        iv = cast("int", value)
        return _SMALL_INT_MIN <= iv <= _SMALL_INT_MAX
    if t is str:
        sv = cast("str", value)
        return not sv or (len(sv) == 1 and ord(sv) < _LATIN1_MAX_ORD)
    return False


def charge_atom(value: object, state: AtomBudgetState, *, is_key: bool = False) -> int:
    """Кэширует размер атома по id; синтаксис кавычек ключа всегда идёт в unique_chars."""
    aid = id(value)
    if (size := state.atom_lens.get(aid)) is None:
        size = primitive_json_len(value)
        state.atom_lens[aid] = size
    quote_pad = 2 if (is_key and type(value) is not str) else 0
    state.unique_chars += quote_pad
    if _is_cpython_singleton(value):
        state.unique_chars += size
    elif aid in state.seen_atoms:
        state.shared_chars += size
    else:
        state.seen_atoms.add(aid)
        state.unique_chars += size
    return size + quote_pad


def charge_container_repeat(size: int, state: AtomBudgetState) -> None:
    """Начисляет повторное вхождение непустого контейнера в единый shared_chars."""
    state.shared_chars += size


def exceeds_absolute_budget(total: int, state: AtomBudgetState) -> bool:
    """Ранний отказ только по явным абсолютным лимитам (порядок обхода не влияет)."""
    if state.max_expanded_chars is not None and total > state.max_expanded_chars:
        return True
    return state.max_shared_chars is not None and state.shared_chars > state.max_shared_chars


def exceeds_final_budget(state: AtomBudgetState) -> bool:
    """Проверка относительного потолка после полного обхода (независимо от порядка ключей)."""
    if state.max_shared_chars is not None:
        return state.shared_chars > state.max_shared_chars
    limit = max(RESUME_JSON_MAX_SHARED_CHARS, state.unique_chars * _DEFAULT_MAX_SHARED_RATIO)
    return state.shared_chars > limit
