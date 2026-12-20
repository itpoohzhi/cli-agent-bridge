"""Матрица паритета AGY и проверка полноты покрытия на стороне Hub."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field


PROTOCOL_FEATURES: tuple[str, ...] = (
    "ban_dash_p",
    "effort_required",
    "sqlite_reasoning",
    "tool_emulation",
    "zero_canon",
    "lossless_delivery",
    "session_continuity",
    "tool_call_cap",
)


@dataclass(frozen=True)
class ParityItem:
    """Элемент матрицы паритета со статусом покрытия на стороне Hub."""

    id: str
    hub_status: str = "unknown"
    hub_ref: str = ""

    def __post_init__(self) -> None:
        """Считать любой неподдерживаемый статус неизвестным."""
        if self.hub_status not in ("covered", "missing", "unknown"):
            object.__setattr__(self, "hub_status", "unknown")


@dataclass(frozen=True)
class ParityReport:
    """Неизменяемый отчёт о полноте покрытия матрицы паритета."""

    items: tuple[ParityItem, ...]
    missing: tuple[str, ...]
    unknown: tuple[str, ...]
    gate_pass: bool = field(init=False)

    def __post_init__(self) -> None:
        """Разрешить прохождение проверки только при полном покрытии."""
        object.__setattr__(self, "gate_pass", not self.missing and not self.unknown)


def build_parity_items(reference_keys: Collection[str]) -> list[ParityItem]:
    """Построить матрицу из уникальных эталонных ключей и функций протокола.

    Для последовательностей сохраняется порядок первого появления ключей.
    Остальные коллекции сортируются для детерминированного результата.
    """
    if isinstance(reference_keys, Sequence):
        keys = tuple(dict.fromkeys(reference_keys))
    else:
        keys = tuple(sorted(set(reference_keys)))

    return [ParityItem(id=item_id) for item_id in (*keys, *PROTOCOL_FEATURES)]


def evaluate_parity(
    reference_keys: Collection[str],
    hub_coverage: Mapping[str, str],
) -> ParityReport:
    """Проверить покрытие эталонных ключей и функций протокола.

    Отсутствующие и неподдерживаемые статусы считаются неизвестными.
    Любой отсутствующий или неизвестный элемент блокирует прохождение.
    """
    items = tuple(
        ParityItem(
            id=item.id,
            hub_status=hub_coverage.get(item.id, "unknown"),
        )
        for item in build_parity_items(reference_keys)
    )
    missing = tuple(item.id for item in items if item.hub_status == "missing")
    unknown = tuple(item.id for item in items if item.hub_status == "unknown")

    return ParityReport(items=items, missing=missing, unknown=unknown)


def load_reference_keys(path: str) -> tuple[str, ...]:
    """Загрузить эталонные ключи из JSON-массива строк в кодировке UTF-8.

    При некорректном JSON или несоответствии структуры вызвать ValueError.
    """
    with open(path, encoding="utf-8") as source:
        data: object = json.load(source)

    if not isinstance(data, list) or not all(isinstance(key, str) for key in data):
        raise ValueError("Ожидается JSON-массив строк с эталонными ключами")

    return tuple(data)
