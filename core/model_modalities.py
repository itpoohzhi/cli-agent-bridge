"""SSOT для модальностей моделей (текст, изображения) шлюза и фасада."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import cast

MULTIMODAL_MODELS: tuple[str, ...] = (
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-helium",
    "gemini-3.8-flash",
    "muse-ember-1.0",
    "muse-ember-1.1",
)


def supports_images(model_entry: object = None, model_id: str = "") -> bool:
    """Проверяет, поддерживает ли модель обработку изображений.

    Явный статус images.status == 'unsupported' запрещает изображения.
    Иначе учитываются 'image' в input (без учёта регистра) и legacy-имена.
    """
    if isinstance(model_entry, dict):
        entry = cast(dict[str, object], model_entry)
        images = entry.get("images")
        raw = entry.get("input")
        if not model_id and "id" in entry:
            model_id = str(entry["id"])
    else:
        images = cast(object, getattr(model_entry, "images", None))
        raw = cast(object, getattr(model_entry, "input", None))
        if not model_id and hasattr(model_entry, "id"):
            model_id = str(cast(object, getattr(model_entry, "id", "")))

    status = (
        _route_mapping(images).get("status")
        if isinstance(images, Mapping)
        else cast(object, getattr(images, "status", None))
    )
    if status == "unsupported":
        return False

    if isinstance(raw, (list, tuple, set, frozenset)):
        if any(str(item).strip().lower() == "image" for item in cast(Iterable[object], raw)):
            return True

    mid = (model_id or "").strip().lower()
    if not mid:
        return False

    for base in MULTIMODAL_MODELS:
        if mid == base or mid.startswith(base + "-"):
            return True

    return False


def model_modalities(model_entry: object = None, model_id: str = "") -> list[str]:
    """Возвращает ['text', 'image'], если модель поддерживает изображения, иначе ['text']."""
    return ["text", "image"] if supports_images(model_entry, model_id) else ["text"]


def _route_mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


def has_image_route(model_entry: object, backends: object) -> bool:
    """Каталожное объявление модальностей; не используется для eligibility."""
    routing = (_route_mapping(cast(object, model_entry)).get("routing") if isinstance(model_entry, Mapping)
               else cast(object, getattr(model_entry, "routing", None)))
    routing_map = _route_mapping(routing)
    if routing_map.get("enabled") is False:
        return False
    routes = routing_map.get("routes", ())
    if not isinstance(routes, (list, tuple)):
        return False
    known_backends = _route_mapping(backends)
    for value in cast(Sequence[object], routes):
        route = _route_mapping(value)
        if route.get("enabled") is False:
            continue
        backend_id = route.get("backend")
        if isinstance(backend_id, str) and backend_id in known_backends:
            backend = known_backends[backend_id]
            if not isinstance(backend, Mapping) or _route_mapping(cast(object, backend)).get("enabled", True) is not True:
                continue
        raw = route.get("input", ())
        if isinstance(raw, (list, tuple)) and any(
            isinstance(item, str) and item.strip().lower() == "image"
            for item in cast(Sequence[object], raw)
        ):
            return True
    return False
