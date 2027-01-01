"""Применимость proof изображений (класс II): пустая строка либо код причины."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from typing import cast

from core.delivery_methods import (
    IMPLEMENTED_METHODS as IMPLEMENTED_METHODS,
    INLINE_IMAGE_METHODS as INLINE_IMAGE_METHODS,
    RESIDENT_INLINE_METHODS,
)
from core.image_proof_contract import is_format_explicitly_unsupported, proof_binding_reason

_RESIDENT_INLINE_METHODS = RESIDENT_INLINE_METHODS
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_Hasher = Callable[[str], str]


def _mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


def _items(value: object) -> list[object]:
    return list(cast(list[object], value)) if isinstance(value, (list, tuple)) else []


def _is_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX.fullmatch(value))


def _impl_ok(proof: Mapping[str, object], method: str) -> bool:
    version = proof.get("impl_version")
    return type(version) is int and version == IMPLEMENTED_METHODS.get(method)


def _effort_ok(proof: Mapping[str, object], effort: str) -> bool:
    proven = proof.get("efforts_proven")
    return isinstance(proven, list) and (not effort or effort in cast(list[object], proven))


def _formats_cover(proof: Mapping[str, object], fleet: Mapping[str, object]) -> bool:
    formats = _items(proof.get("formats"))
    limits = _mapping(fleet.get("image_limits"))
    required = _items(limits.get("required_proof_types")) or _items(limits.get("types"))
    return all(kind in formats for kind in required)


def _passthrough_reason(proof: Mapping[str, object], effort: str) -> str:
    if not _impl_ok(proof, "passthrough-image-url"):
        return "impl_version"
    if not proof.get("formats"):
        return "formats"
    return "" if _effort_ok(proof, effort) else "effort"


def _backend_of(
    model: Mapping[str, object], fleet: Mapping[str, object]
) -> Mapping[str, object]:
    backends = _mapping(fleet.get("backends"))
    return _mapping(backends.get(str(model.get("backend") or "")))


def _binary_sha_ok(
    model: Mapping[str, object],
    proof: Mapping[str, object],
    fleet: Mapping[str, object],
    file_sha256: _Hasher,
) -> bool:
    backend = _backend_of(model, fleet)
    ref = _mapping(backend.get("technical_ref")) or _mapping(backend.get("fingerprint"))
    raw_path = ref.get("binary_path")
    path = os.path.expanduser(str(raw_path or ""))
    digest = proof.get("binary_sha256")
    if not path or not _is_sha256_hex(digest):
        return False
    try:
        return file_sha256(path) == digest
    except OSError:
        return False


def _native_path(backend: Mapping[str, object]) -> str:
    # Ключ ищется в обоих блоках: непустой technical_ref может не содержать native-пути.
    for key in ("technical_ref", "fingerprint"):
        raw = _mapping(backend.get(key)).get("native_binary_path")
        if raw:
            return os.path.expanduser(str(raw))
    return ""


def _native_sha_ok(
    model: Mapping[str, object],
    proof: Mapping[str, object],
    fleet: Mapping[str, object],
    file_sha256: _Hasher,
) -> bool:
    # Fail-closed: объявленный native_binary_sha256 требует и валидный hex, и native-путь у backend.
    if "native_binary_sha256" not in proof:
        return True
    digest = proof["native_binary_sha256"]
    path = _native_path(_backend_of(model, fleet))
    if not path or not _is_sha256_hex(digest):
        return False
    try:
        return file_sha256(path) == digest
    except OSError:
        return False


def _resident_inline_reason(
    model: Mapping[str, object],
    proof: Mapping[str, object],
    method: str,
    effort: str,
    fleet: Mapping[str, object],
    file_sha256: _Hasher,
) -> str:
    if not _impl_ok(proof, method):
        return "impl_version"
    formats = _items(proof.get("formats"))
    if not formats or not all(isinstance(kind, str) for kind in formats):
        return "formats"
    if not _formats_cover(proof, fleet):
        return "formats"
    if not _effort_ok(proof, effort):
        return "effort"
    if not _binary_sha_ok(model, proof, fleet, file_sha256):
        return "binary_sha"
    return "" if _native_sha_ok(model, proof, fleet, file_sha256) else "native_binary_sha"


def _legacy_reason(
    proof: Mapping[str, object],
    effort: str,
    fleet: Mapping[str, object],
    file_sha256: _Hasher,
    method_impl_version: object,
) -> str:
    ref = _mapping(fleet.get("technical_ref"))
    path = os.path.expanduser(str(ref.get("droid_binary_path") or ""))
    if not path or file_sha256(path) != str(proof.get("droid_binary_sha256") or ""):
        return "droid_binary_sha"
    if proof.get("impl_version") != method_impl_version:
        return "impl_version"
    if not _formats_cover(proof, fleet):
        return "formats"
    if effort and effort not in _items(proof.get("efforts_proven")):
        return "effort"
    return ""


def image_format_reason(model: Mapping[str, object], mime: str) -> str:
    """Возвращает ``format_unsupported`` для явно запрещённого MIME-типа, иначе пустую строку."""
    images = _mapping(model.get("images"))
    try:
        unsupported = is_format_explicitly_unsupported(images, mime)
    except ValueError:
        return "unsupported_formats_malformed"
    return "format_unsupported" if unsupported else ""


def image_proof_reason(
    model: Mapping[str, object],
    effort: str = "",
    *,
    fleet: Mapping[str, object],
    file_sha256: _Hasher,
    method_impl_version: object,
) -> str:
    """Применимость proof (класс II) -> пустая строка (ок) или причина деградации.

    Сначала проверяется привязка proof к модели, затем ветки: passthrough-image-url,
    резидентные inline-методы и прежняя (workspace-read и прочие).
    Ошибка чтения бинаря — тоже несовпадение.
    """
    raw = _mapping(model.get("images")).get("proof")
    if not raw:
        return ""
    if not isinstance(raw, Mapping):
        return "proof"
    proof = cast(Mapping[str, object], raw)
    binding = proof_binding_reason(str(model.get("id") or ""), proof)
    if binding:
        return binding
    method = proof.get("method")
    if method == "passthrough-image-url":
        return _passthrough_reason(proof, effort)
    if isinstance(method, str) and method in _RESIDENT_INLINE_METHODS:
        return _resident_inline_reason(model, proof, method, effort, fleet, file_sha256)
    return _legacy_reason(proof, effort, fleet, file_sha256, method_impl_version)
