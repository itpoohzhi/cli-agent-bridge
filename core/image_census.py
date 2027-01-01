"""Чистая provider-agnostic проверка image census без зависимостей от вендоров.

Модуль не выполняет ввод-вывод: хэширование бинарников передаётся через колбэк.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import cast

from core.delivery_methods import IMPLEMENTED_METHODS
from core.image_proof_contract import proof_binding_reason, unsupported_formats_of

_BINARY_CHECKS: tuple[tuple[str, str], ...] = (
    ("binary_path", "binary_sha256"),
    ("native_binary_path", "native_binary_sha256"),
)


def _as_mapping(value: object) -> Mapping[str, object]:
    """Возвращает Mapping[str, object] или пустой словарь."""
    if isinstance(value, Mapping):
        return cast("Mapping[str, object]", value)
    return {}


def _str_list(value: object) -> list[str]:
    """Извлекает строковые элементы из list/tuple."""
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in cast("Sequence[object]", value) if isinstance(item, str)]


def _str_set(value: object) -> set[str]:
    """Извлекает множество строковых элементов из последовательности или множества."""
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {item for item in cast("Iterable[object]", value) if isinstance(item, str)}


def _mapping_list(value: object) -> list[Mapping[str, object]]:
    """Извлекает элементы-словари из list/tuple."""
    if not isinstance(value, (list, tuple)):
        return []
    return [
        cast("Mapping[str, object]", item)
        for item in cast("Sequence[object]", value)
        if isinstance(item, Mapping)
    ]


def _resolve_binary_path(
    model: Mapping[str, object],
    catalog: Mapping[str, object],
    key: str,
) -> str:
    """Находит путь к бинарнику в fingerprint/technical_ref backend, модели или каталога."""
    backend_name = model.get("backend")
    backends = _as_mapping(catalog.get("backends"))
    backend = (
        _as_mapping(backends.get(backend_name)) if isinstance(backend_name, str) else {}
    )
    sources = (
        _as_mapping(backend.get("fingerprint")),
        _as_mapping(backend.get("technical_ref")),
        _as_mapping(model.get("fingerprint")),
        _as_mapping(model.get("technical_ref")),
        _as_mapping(catalog.get("technical_ref")),
    )
    for src in sources:
        raw = src.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _verify_binary_sha(
    mid: str,
    label: str,
    path: str,
    expected: object,
    file_sha256: Callable[[str], str],
) -> str | None:
    """Сверяет ожидаемый SHA-256 бинарника с вычисленным через file_sha256."""
    if not path or not isinstance(expected, str) or not expected:
        return None
    try:
        live = file_sha256(path)
    except (OSError, ValueError) as exc:
        return f"{label} unreadable ({path}) for {mid}: {exc}"
    if live != expected:
        return f"{label} sha mismatch for {mid}: proof={expected} != live={live}"
    return None


def _format_overlap(
    images: Mapping[str, object],
    proof: Mapping[str, object],
) -> list[str]:
    """Возвращает отсортированное пересечение proof.formats и unsupported_formats."""
    proven = {item.strip().lower() for item in _str_list(proof.get("formats")) if item.strip()}
    return sorted(proven & unsupported_formats_of(images))


def _census_sha_mismatch(proof: Mapping[str, object], census_sha256: str) -> bool:
    """Проверяет расхождение proof.census_sha256 с переданным хэшем census."""
    recorded = proof.get("census_sha256")
    return bool(census_sha256) and isinstance(recorded, str) and recorded != census_sha256


def _check_proof_metadata(
    mid: str,
    images: Mapping[str, object],
    proof: Mapping[str, object],
    census_sha256: str,
) -> list[str]:
    """Проверяет impl_version, привязку model_id/digest, форматы и census_sha256."""
    errs: list[str] = []
    method = proof.get("method")
    expected_impl = IMPLEMENTED_METHODS.get(method) if isinstance(method, str) else None
    if expected_impl is None or proof.get("impl_version") != expected_impl:
        errs.append(f"proof.impl_version mismatch for {mid}")
    binding_reason = proof_binding_reason(mid, proof)
    if binding_reason:
        errs.append(f"proof binding failed for {mid}: {binding_reason}")
    overlap = _format_overlap(images, proof)
    if overlap:
        errs.append(f"proof.formats overlaps unsupported_formats for {mid}: {overlap}")
    if _census_sha_mismatch(proof, census_sha256):
        errs.append(f"proof.census_sha256 mismatch for {mid}")
    return errs


def _check_efforts(
    mid: str,
    model: Mapping[str, object],
    proof: Mapping[str, object],
    require_all: bool,
    efforts_missing: dict[str, list[str]],
) -> list[str]:
    """Проверяет покрытие model.efforts доказанными efforts_proven."""
    missing = sorted(_str_set(model.get("efforts")) - _str_set(proof.get("efforts_proven")))
    if not missing:
        return []
    efforts_missing[mid] = missing
    if require_all:
        return [f"efforts_missing for {mid}: {missing}"]
    return []


def _check_binary_hashes(
    mid: str,
    model: Mapping[str, object],
    catalog: Mapping[str, object],
    proof: Mapping[str, object],
    file_sha256: Callable[[str], str] | None,
) -> list[str]:
    """Сверяет SHA-256 wrapper и native бинарников, если передан file_sha256."""
    if file_sha256 is None:
        return []
    errs: list[str] = []
    for path_key, sha_key in _BINARY_CHECKS:
        path = _resolve_binary_path(model, catalog, path_key)
        err = _verify_binary_sha(mid, sha_key, path, proof.get(sha_key), file_sha256)
        if err:
            errs.append(err)
    return errs


def _check_confirmed_model(
    mid: str,
    model: Mapping[str, object],
    catalog: Mapping[str, object],
    require_all: bool,
    efforts_missing: dict[str, list[str]],
    file_sha256: Callable[[str], str] | None,
    census_sha256: str,
) -> list[str]:
    """Выполняет полный набор проверок для confirmed-модели."""
    images = _as_mapping(model.get("images"))
    proof = _as_mapping(images.get("proof"))
    errs = _check_proof_metadata(mid, images, proof, census_sha256)
    errs.extend(_check_efforts(mid, model, proof, require_all, efforts_missing))
    errs.extend(_check_binary_hashes(mid, model, catalog, proof, file_sha256))
    return errs


def _advertised_image_ids(parsed: Mapping[str, object]) -> list[str]:
    """Возвращает отсортированные id моделей профиля с input image."""
    ids: list[str] = []
    for model in _mapping_list(parsed.get("models")):
        mid = model.get("id")
        if isinstance(mid, str) and "image" in _str_list(model.get("input")):
            ids.append(mid)
    return sorted(ids)


def _check_profiles(
    profiles: Mapping[str, Mapping[str, object] | None],
    confirmed: set[str],
    info: dict[str, object],
) -> list[str]:
    """Проверяет, что каждый профиль рекламирует ровно множество confirmed."""
    errs: list[str] = []
    for name, parsed in profiles.items():
        if parsed is None:
            continue
        advertised = _advertised_image_ids(parsed)
        info[f"advertised_{name}"] = advertised
        if set(advertised) != confirmed:
            errs.append(
                f"profile {name} advertised {advertised} != census confirmed {sorted(confirmed)}"
            )
    return errs


def _collect_catalog_maps(
    models: Sequence[Mapping[str, object]],
) -> tuple[dict[str, object], dict[str, bool]]:
    """Собирает карты статусов images и наличия input image по id модели."""
    status_map: dict[str, object] = {}
    input_map: dict[str, bool] = {}
    for model in models:
        mid = model.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        status_map[mid] = _as_mapping(model.get("images")).get("status")
        input_map[mid] = "image" in _str_list(model.get("input"))
    return status_map, input_map


def _has_probe_status(models: Sequence[Mapping[str, object]]) -> bool:
    """Проверяет наличие статуса probe хотя бы у одной модели каталога."""
    return any(_as_mapping(m.get("images")).get("status") == "probe" for m in models)


def _check_catalog_models(
    models: Sequence[Mapping[str, object]],
    status_map: Mapping[str, object],
    input_map: Mapping[str, bool],
    catalog: Mapping[str, object],
    require_all: bool,
    efforts_missing: dict[str, list[str]],
    file_sha256: Callable[[str], str] | None,
    census_sha256: str,
) -> list[str]:
    """Проверяет все модели каталога: unconfirmed без input image и confirmed-доказательства."""
    errs: list[str] = []
    for model in models:
        mid = model.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        if status_map.get(mid) != "confirmed":
            if input_map.get(mid):
                errs.append(f"input image without confirmed status: {mid}")
            continue
        errs.extend(
            _check_confirmed_model(
                mid, model, catalog, require_all, efforts_missing, file_sha256, census_sha256
            )
        )
    return errs


def evaluate_image_census(
    census: Mapping[str, object],
    catalog: Mapping[str, object],
    profiles: Mapping[str, Mapping[str, object] | None] | None = None,
    *,
    file_sha256: Callable[[str], str] | None = None,
    census_sha256: str = "",
) -> tuple[list[str], dict[str, object]]:
    """Оценивает соответствие каталога, профилей и proof-доказательств image census."""
    errs: list[str] = []
    efforts_missing: dict[str, list[str]] = {}
    census_confirmed = _str_set(census.get("confirmed"))
    models = _mapping_list(catalog.get("models"))
    status_map, input_map = _collect_catalog_maps(models)
    fleet_confirmed = {mid for mid, st in status_map.items() if st == "confirmed"}
    info: dict[str, object] = {
        "fleet_confirmed": sorted(fleet_confirmed),
        "census_confirmed": sorted(census_confirmed),
        "efforts_missing": efforts_missing,
    }
    if census_sha256:
        info["census_sha256"] = census_sha256
    if fleet_confirmed != census_confirmed:
        errs.append(
            f"confirmed mismatch: fleet={sorted(fleet_confirmed)} != census={sorted(census_confirmed)}"
        )
    if _has_probe_status(models):
        errs.append("probe status is forbidden in production catalog")
    if profiles is not None:
        errs.extend(_check_profiles(profiles, census_confirmed, info))
    raw_req = census.get("require_all_efforts", True)
    require_all = raw_req if isinstance(raw_req, bool) else True
    errs.extend(
        _check_catalog_models(
            models, status_map, input_map, catalog, require_all, efforts_missing, file_sha256, census_sha256
        )
    )
    return errs, info
