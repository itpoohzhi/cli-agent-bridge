"""Чистый контракт image-proof: привязка доказательства к модели и бинарникам.

Модуль не выполняет ввод-вывод: только проверки и хэширование переданных данных.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import cast

PROOF_SCHEMA_V2 = 2

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_V2_BINDING_KEYS = (
    "native_binary_sha256", "proof_binding_digest", "composite_sha256", "receipt_ref",
)


def is_sha256_hex(value: object) -> bool:
    """Проверяет, что значение - ровно 64 hex-символа в нижнем регистре."""
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _sha256_text(text: str) -> str:
    """Возвращает SHA-256 строки в кодировке UTF-8."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_composite_sha256(wrapper_sha256: str, native_sha256: str) -> str:
    """Объединяет хэши wrapper и native в один детерминированный SHA-256.

    Порядок аргументов значим. Невалидный hex приводит к ``ValueError``.
    """
    if not is_sha256_hex(wrapper_sha256):
        raise ValueError("wrapper_sha256 must be 64 lowercase hex characters")
    if not is_sha256_hex(native_sha256):
        raise ValueError("native_sha256 must be 64 lowercase hex characters")
    return _sha256_text(f"{wrapper_sha256}:{native_sha256}")


def compute_proof_binding_digest(
    model_id: str,
    method: str,
    formats: Sequence[str],
    efforts_proven: Sequence[str],
    composite_sha256: str = "",
) -> str:
    """Считает SHA-256 канонического JSON, привязывающего proof к модели.

    ``formats`` и ``efforts_proven`` трактуются как наборы: их порядок
    не влияет на результат.
    """
    payload: dict[str, object] = {
        "model_id": model_id,
        "method": method,
        "formats": sorted(formats),
        "efforts_proven": sorted(efforts_proven),
        "composite_sha256": composite_sha256,
    }
    return _sha256_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def _parse_unsupported(raw: object) -> frozenset[str]:
    """Строго разбирает список MIME-типов ``image/*``.

    Любое отклонение от формата приводит к ``ValueError``.
    """
    if not isinstance(raw, (list, tuple)):
        raise ValueError("unsupported_formats_malformed")
    names: set[str] = set()
    for item in cast("Sequence[object]", raw):
        name = item.strip().lower() if isinstance(item, str) else ""
        if not name.startswith("image/"):
            raise ValueError("unsupported_formats_malformed")
        names.add(name)
    return frozenset(names)


def unsupported_formats_of(images_meta: Mapping[str, object]) -> frozenset[str]:
    """Читает декларативный список неподдерживаемых форматов.

    Список берётся из ``unsupported_formats`` верхнего уровня и/или из
    ``proof.unsupported_formats``. Если заданы оба, они обязаны совпадать.
    Некорректный список или расхождение приводят к ``ValueError``.
    """
    sources: list[Mapping[str, object]] = [images_meta]
    proof = images_meta.get("proof")
    if isinstance(proof, Mapping):
        sources.append(cast("Mapping[str, object]", proof))
    declared = [
        _parse_unsupported(source["unsupported_formats"])
        for source in sources
        if "unsupported_formats" in source
    ]
    if len(set(declared)) > 1:
        raise ValueError("unsupported_formats_mismatch")
    return declared[0] if declared else frozenset()


def _str_items(value: object) -> tuple[str, ...] | None:
    """Возвращает кортеж строк или ``None``, если это не список строк."""
    if not isinstance(value, (list, tuple)):
        return None
    items = cast("Sequence[object]", value)
    strings = tuple(item for item in items if isinstance(item, str))
    return strings if len(strings) == len(items) else None


def _digest_matches(model_id: str, proof: Mapping[str, object]) -> bool:
    """Пересчитывает digest по полям proof и сравнивает с записанным."""
    method = proof.get("method")
    composite = proof.get("composite_sha256", "")
    formats = _str_items(proof.get("formats"))
    efforts = _str_items(proof.get("efforts_proven"))
    if not isinstance(method, str) or not isinstance(composite, str):
        return False
    if formats is None or efforts is None:
        return False
    expected = compute_proof_binding_digest(model_id, method, formats, efforts, composite)
    return proof.get("proof_binding_digest") == expected


def _composite_matches(proof: Mapping[str, object]) -> bool:
    """Проверяет формат composite и его соответствие хэшам бинарников.

    Соответствие сверяется, только если оба хэша бинарников заданы и валидны.
    """
    composite = proof.get("composite_sha256")
    if not is_sha256_hex(composite):
        return False
    wrapper = proof.get("binary_sha256")
    native = proof.get("native_binary_sha256")
    if not isinstance(wrapper, str) or not is_sha256_hex(wrapper):
        return True
    if not isinstance(native, str) or not is_sha256_hex(native):
        return True
    return composite == compute_composite_sha256(wrapper, native)


def proof_binding_reason(model_id: str, proof: Mapping[str, object]) -> str:
    """Возвращает причину отказа в привязке proof или пустую строку.

    Чистый legacy v1 (без ``model_id`` и полей v2) принимается. Поле v2 без
    ``model_id`` отклоняется: удаление ``model_id`` не превращает proof в legacy.
    """
    if "model_id" not in proof:
        return "model_id_missing" if any(key in proof for key in _V2_BINDING_KEYS) else ""
    recorded = proof["model_id"]
    if not isinstance(recorded, str) or recorded != model_id:
        return "model_id_mismatch"
    if "native_binary_sha256" in proof and not is_sha256_hex(proof["native_binary_sha256"]):
        return "native_binary_sha_invalid"
    if "composite_sha256" in proof and not _composite_matches(proof):
        return "composite_sha_mismatch"
    if "proof_binding_digest" in proof and not _digest_matches(model_id, proof):
        return "proof_binding_mismatch"
    return ""


def is_format_explicitly_unsupported(images_meta: Mapping[str, object], mime: str) -> bool:
    """Проверяет, объявлен ли MIME-тип неподдерживаемым.

    Пробрасывает ``ValueError`` из ``unsupported_formats_of``.
    """
    return mime.strip().lower() in unsupported_formats_of(images_meta)
