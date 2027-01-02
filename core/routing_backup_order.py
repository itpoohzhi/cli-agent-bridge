"""Чистые правила порядка резервных транспортов AD-009 v2 (без I/O и env)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

BACKUP_ORDER_SCHEMA_VERSION: int = 2
SUPPORTED_SCHEMA_VERSIONS: tuple[int, ...] = (1, 2)


def validate_backup_order(
    raw: object, id_validator: Callable[[object, str], str], error_cls: type[ValueError]
) -> dict[str, tuple[str, ...]]:
    """Строго валидирует отображение model -> упорядоченный список резервных backend."""
    if not isinstance(raw, Mapping):
        raise error_cls("invalid_backup_order_mapping")
    result: dict[str, tuple[str, ...]] = {}
    for key, value in raw.items():
        model_id = id_validator(key, "model")
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
            raise error_cls("invalid_backup_order_list")
        backends = tuple(id_validator(item, "backend") for item in value)
        if len(set(backends)) != len(backends):
            raise error_cls("duplicate_backup_order_backend")
        result[model_id] = backends
    return result


def build_backup_rank(routing: Mapping[str, object] | None) -> dict[str, int]:
    """Строит позиции backend из routing.backup_order (первое вхождение выигрывает)."""
    order = routing.get("backup_order") if routing is not None else None
    if not isinstance(order, Sequence) or isinstance(order, (str, bytes, bytearray)):
        return {}
    rank: dict[str, int] = {}
    for position, backend in enumerate(order):
        if isinstance(backend, str) and backend:
            rank.setdefault(backend, position)
    return rank
