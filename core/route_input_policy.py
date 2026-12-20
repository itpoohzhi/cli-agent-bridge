"""Помощники компиляции маршрутов: eligible-транспорт и image-канон input."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.catalog_routes import RouteProvider, RouteRecord

__all__ = ("eligible_providers", "normalize_image_input")


def eligible_providers(providers: Iterable[RouteProvider]) -> tuple[RouteProvider, ...]:
    """Включённые провайдеры с исполняемым транспортом (bridge или direct)."""
    return tuple(
        p for p in providers if p.enabled and (p.transport.bridge is not None or p.transport.direct is not None)
    )


def normalize_image_input(routes: list[RouteRecord]) -> None:
    """Image-модальность в любом маршруте обязывает text-канон input везде."""
    if any(item.lower() == "image" for route in routes for item in route.get("input", ())):
        for route in routes:
            _ = route.setdefault("input", ["text"])
