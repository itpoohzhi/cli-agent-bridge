"""Чистая нормализация моделей schema 2/3 и закрытых наборов маршрутов."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import NotRequired, TypedDict, TypeGuard, cast

from core.delivery_methods import (
    FLAT_PROOF_METHODS as _FLAT_PROOF_METHODS,
    IMPLEMENTED_METHODS as IMPLEMENTED_METHODS,
    RESIDENT_INLINE_METHODS as _RESIDENT_INLINE_METHODS,
)
from core.effort_policy import EFFORT_LEVELS as _RANKED_EFFORT_LEVELS
from core.image_proof_contract import is_sha256_hex, proof_binding_reason
from core.routing_contract import FleetViolation
from core.routing_schema import RoutingDocument, validate_model_routing

FLEET_MODEL_KEYS = frozenset({
    "id", "backend", "name", "efforts", "default_effort", "context_window", "safe_input_tokens",
    "max_tokens", "input", "images", "policy_lines", "upstream_model", "effective_context_bp",
    "resident", "pool_size", "alias_of", "routing", "output_budget_injection",
})
EFFORT_LEVELS = ("off", *_RANKED_EFFORT_LEVELS)
IMAGE_STATUSES = ("unsupported", "unverified", "probe", "confirmed")
_PROOF_KEYS = frozenset({
    "droid_version", "droid_binary_sha256", "method", "impl_version", "formats",
})
_PASSTHROUGH_PROOF_KEYS = frozenset({
    "method", "impl_version", "formats", "efforts_proven", "verified_at",
})
_OPTIONAL_PROOF_STRINGS = frozenset({
    "model_id", "native_binary_sha256", "composite_sha256", "receipt_ref", "proof_binding_digest",
})
_FLAT_KNOWN_KEYS = _PASSTHROUGH_PROOF_KEYS | _OPTIONAL_PROOF_STRINGS | {"unsupported_formats"}


class BackendState(TypedDict):
    """Минимальная проекция предварительно проверенной записи backend."""

    enabled: bool


class NormalizedImages(TypedDict):
    """Проверенное состояние поддержки изображений без потери proof."""

    status: str
    cli_registry: str
    method: str | None
    proof: object
    unsupported_formats: NotRequired[list[str]]


class NormalizedModel(TypedDict):
    """Совместимый результат загрузчика с аддитивной routing metadata."""

    id: str
    backend: str
    name: str
    efforts: list[str]
    default_effort: str
    context_window: int
    input: list[str]
    images: NormalizedImages
    upstream_model: NotRequired[str]
    routing: NotRequired[RoutingDocument]


def _str_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(
        isinstance(item, str) for item in cast(list[object], value)
    )


def _image_mimes(value: object) -> TypeGuard[list[str]]:
    return _str_list(value) and all(item.startswith("image/") for item in value)


def _unsupported_formats(
    source: Mapping[str, object], mid: str, formats: Sequence[str] = (),
) -> list[str] | None:
    if "unsupported_formats" not in source:
        return None
    unsupported = source["unsupported_formats"]
    if not _image_mimes(unsupported):
        raise FleetViolation("confirmed_proof_malformed", mid)
    supported = {mime.strip().lower() for mime in formats}
    if not supported.isdisjoint(mime.strip().lower() for mime in unsupported):
        raise FleetViolation("confirmed_proof_malformed", mid)
    return unsupported


def _model_backend(
    item: Mapping[str, object], mid: str, schema: int, backends: Mapping[str, BackendState],
) -> str:
    if schema != 3:
        return "droid"
    if set(item) - FLEET_MODEL_KEYS:
        raise FleetViolation("model_key_unknown", mid)
    backend_id = item.get("backend")
    if not isinstance(backend_id, str) or backend_id not in backends:
        raise FleetViolation("model_backend_unknown", mid)
    return backend_id


def _model_efforts(item: Mapping[str, object], mid: str) -> list[str]:
    efforts = item.get("efforts")
    if not _str_list(efforts) or not efforts:
        raise FleetViolation("efforts_invalid", mid)
    if any(effort not in EFFORT_LEVELS for effort in efforts):
        raise FleetViolation("efforts_invalid", mid)
    if item.get("default_effort") not in efforts:
        raise FleetViolation("default_effort_invalid", mid)
    return efforts


def _passthrough_proof_header(proof: Mapping[str, object], mid: str, method: str) -> None:
    version, formats = proof.get("impl_version"), proof.get("formats")
    verified = proof.get("verified_at")
    if (
        not _PASSTHROUGH_PROOF_KEYS.issubset(proof)
        or proof.get("method") != method
        or type(version) is not int
        or version != IMPLEMENTED_METHODS.get(method)
        or not _image_mimes(formats) or not formats
        or not isinstance(verified, str)
        or not re.match(r"^\d{4}-\d{2}-\d{2}(?:$|T)", verified)
        or any(
            not isinstance(value, str) for key, value in proof.items() if key not in _FLAT_KNOWN_KEYS
        )
        or (method in _RESIDENT_INLINE_METHODS and not is_sha256_hex(proof.get("binary_sha256")))
    ):
        raise FleetViolation("confirmed_proof_malformed", mid)
    try:
        _ = datetime.fromisoformat(verified)
    except ValueError as error:
        raise FleetViolation("confirmed_proof_malformed", mid) from error


def _proof_header(raw: object, mid: str, method: object) -> Mapping[str, object]:
    if not isinstance(raw, dict):
        raise FleetViolation("confirmed_proof_malformed", mid)
    proof = cast(Mapping[str, object], raw)
    if isinstance(method, str) and method in _FLAT_PROOF_METHODS:
        _passthrough_proof_header(proof, mid, method)
        return proof
    if (
        not _PROOF_KEYS.issubset(proof)
        or not isinstance(proof.get("droid_version"), str)
        or not is_sha256_hex(proof.get("droid_binary_sha256"))
        or proof.get("method") != method
        or type(proof.get("impl_version")) is not int
    ):
        raise FleetViolation("confirmed_proof_malformed", mid)
    return proof


def validate_proof(
    model_id: str, images: Mapping[str, object], method: object, efforts: Sequence[str]
) -> None:
    """Проверяет proof и его привязку; без model_id принимается только чистый legacy v1."""
    raw = images.get("proof")
    if raw is None:
        raise FleetViolation("confirmed_proof_missing", model_id)
    proof = _proof_header(raw, model_id, method)
    formats, proven = proof.get("formats"), proof.get("efforts_proven")
    if not _str_list(formats) or not _str_list(proven):
        raise FleetViolation("confirmed_proof_malformed", model_id)
    if not proven or len(set(proven)) != len(proven) or any(p not in efforts for p in proven):
        raise FleetViolation("confirmed_efforts_proven_invalid", model_id)
    reason = proof_binding_reason(model_id, proof)
    if reason:
        raise FleetViolation(reason, model_id)
    if any(key in proof and not isinstance(proof[key], str) for key in _OPTIONAL_PROOF_STRINGS):
        raise FleetViolation("confirmed_proof_malformed", model_id)
    declared = [_unsupported_formats(source, model_id, formats) for source in (proof, images)]
    if len({frozenset(m.strip().lower() for m in v) for v in declared if v is not None}) > 1:
        raise FleetViolation("confirmed_proof_malformed", model_id)


def _image_capabilities(
    mid: str, images: Mapping[str, object], inputs: list[str], efforts: list[str], image_probe: bool,
) -> None:
    status, method = images["status"], images.get("method")
    if images.get("cli_registry") == "explicit_unsupported" and status != "unsupported":
        raise FleetViolation("status_inconsistent", mid)
    if status in ("unsupported", "unverified") and (
        method is not None or [kind for kind in inputs if kind != "tools"] != ["text"]
    ):
        raise FleetViolation("status_inconsistent", mid)
    image_inputs = {"text", "image"}.issubset(inputs)
    if status == "confirmed":
        if method is None:
            raise FleetViolation("confirmed_method_missing", mid)
        if not image_inputs:
            raise FleetViolation("confirmed_input_missing", mid)
        validate_proof(mid, images, method, efforts)
    if status == "probe":
        if method is None or not image_inputs:
            raise FleetViolation("status_inconsistent", mid)
        if not image_probe:
            raise FleetViolation("probe_flag_missing", mid)


def _model_images(
    item: Mapping[str, object], mid: str, efforts: list[str], image_probe: bool
) -> NormalizedImages:
    raw = item.get("images")
    if not isinstance(raw, dict):
        raise FleetViolation("status_invalid", mid)
    images = cast(Mapping[str, object], raw)
    if images.get("status") not in IMAGE_STATUSES:
        raise FleetViolation("status_invalid", mid)
    inputs = item.get("input", ["text"])
    if not _str_list(inputs):
        raise FleetViolation("status_inconsistent", mid)
    _image_capabilities(mid, images, inputs, efforts, image_probe)
    method = images.get("method")
    if method is not None and (not isinstance(method, str) or method not in IMPLEMENTED_METHODS):
        raise FleetViolation("method_not_implemented", mid)
    default_registry = "implicit_supported" if images["status"] == "unverified" else ""
    result = NormalizedImages(
        status=str(images["status"]),
        cli_registry=str(images.get("cli_registry", default_registry) or ""),
        method=method,
        proof=images.get("proof"),
    )
    unsupported = _unsupported_formats(images, mid)
    if unsupported is not None:
        result["unsupported_formats"] = unsupported
    return result


def _model_routing(
    item: Mapping[str, object], mid: str, backends: Mapping[str, BackendState]
) -> RoutingDocument | None:
    if "routing" not in item:
        return None
    try:
        return validate_model_routing(item["routing"], backends.keys())
    except ValueError as error:
        raise FleetViolation(str(error), mid) from error


def _model_enabled(
    backend_id: str, backends: Mapping[str, BackendState], routing: RoutingDocument | None,
) -> bool:
    if routing is None:
        return backends[backend_id]["enabled"]
    # Отключённый владелец не должен скрывать живые альтернативы или менять hash.
    return any(backends[route["backend"]]["enabled"] for route in routing["routes"])


def _context_window(item: Mapping[str, object], mid: str) -> int:
    try:
        return int(cast(int | str, item.get("context_window") or 0))
    except (ValueError, TypeError, OverflowError) as error:
        raise FleetViolation("context_window_invalid", mid) from error


def normalize_model(
    item: Mapping[str, object],
    mid: str,
    schema: int,
    backends: Mapping[str, BackendState],
    image_probe: bool,
) -> NormalizedModel | None:
    """Проверяет всю модель до фильтра enabled, не отбрасывая плохие маршруты.

    Ошибки используют leaf FleetViolation; backend_adapter должен реэкспортировать
    тот же класс. Без routing сохраняется прежняя нормализация schema 2/3.
    """
    backend_id = _model_backend(item, mid, schema, backends)
    efforts = _model_efforts(item, mid)
    images = _model_images(item, mid, efforts, image_probe)
    routing = _model_routing(item, mid, backends)
    if not _model_enabled(backend_id, backends, routing):
        return None
    result = NormalizedModel(
        id=mid,
        backend=backend_id,
        name=str(item.get("name") or mid),
        efforts=list(efforts),
        default_effort=str(item["default_effort"]),
        context_window=_context_window(item, mid),
        input=list(cast(list[str], item.get("input", ["text"]))),
        images=images,
    )
    upstream_model = item.get("upstream_model")
    if isinstance(upstream_model, str) and upstream_model.strip():
        result["upstream_model"] = upstream_model.strip()
    if routing is not None:
        result["routing"] = routing
    return result
