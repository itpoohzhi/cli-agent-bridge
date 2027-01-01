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
_DROID_CHECK: tuple[str, str] = ("droid_binary_path", "droid_binary_sha256")


def _as_mapping(value: object) -> Mapping[str, object]:
    return cast("Mapping[str, object]", value) if isinstance(value, Mapping) else {}


def _str_list(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in cast("Sequence[object]", value) if isinstance(item, str)]


def _str_set(value: object) -> set[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {item for item in cast("Iterable[object]", value) if isinstance(item, str)}


def _mapping_list(value: object) -> list[Mapping[str, object]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [cast("Mapping[str, object]", i) for i in cast("Sequence[object]", value) if isinstance(i, Mapping)]


def _resolve_binary_path(model: Mapping[str, object], catalog: Mapping[str, object], key: str) -> str:
    """Находит путь к бинарнику: technical_ref перед fingerprint (backend, модель, каталог)."""
    backend_name = model.get("backend")
    backends = _as_mapping(catalog.get("backends"))
    backend = _as_mapping(backends.get(backend_name)) if isinstance(backend_name, str) else {}
    sources = (
        _as_mapping(backend.get("technical_ref")),
        _as_mapping(backend.get("fingerprint")),
        _as_mapping(model.get("technical_ref")),
        _as_mapping(model.get("fingerprint")),
        _as_mapping(catalog.get("technical_ref")),
    )
    for src in sources:
        raw = src.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _verify_binary_sha(
    mid: str, label: str, path: str, expected: object, file_sha256: Callable[[str], str]
) -> str | None:
    """Сверяет SHA-256 бинарника (fail-closed при пустом/нестроковом expected или отсутствии path)."""
    if not isinstance(expected, str) or not expected.strip():
        return f"{label} missing or invalid for {mid}: {expected!r}"
    if not path:
        return f"{label} path missing for {mid}"
    try:
        live = file_sha256(path)
    except (OSError, ValueError) as exc:
        return f"{label} unreadable ({path}) for {mid}: {exc}"
    if live != expected:
        return f"{label} sha mismatch for {mid}: proof={expected} != live={live}"
    return None


def _format_overlap(mid: str, images: Mapping[str, object], proof: Mapping[str, object]) -> list[str]:
    """Проверяет пересечение proof.formats и unsupported_formats (fail-closed на ValueError)."""
    try:
        unsupported = unsupported_formats_of(images)
    except ValueError as exc:
        return [f"unsupported_formats malformed for {mid}: {exc}"]
    proven = {item.strip().lower() for item in _str_list(proof.get("formats")) if item.strip()}
    overlap = sorted(proven & unsupported)
    return [f"proof.formats overlaps unsupported_formats for {mid}: {overlap}"] if overlap else []


def _check_proof_metadata(
    mid: str, images: Mapping[str, object], proof: Mapping[str, object], census_sha256: str
) -> list[str]:
    errs: list[str] = []
    method = proof.get("method")
    expected_impl = IMPLEMENTED_METHODS.get(method) if isinstance(method, str) else None
    if expected_impl is None or proof.get("impl_version") != expected_impl:
        errs.append(f"proof.impl_version mismatch for {mid}")
    binding_reason = proof_binding_reason(mid, proof)
    if binding_reason:
        errs.append(f"proof binding failed for {mid}: {binding_reason}")
    errs.extend(_format_overlap(mid, images, proof))
    recorded = proof.get("census_sha256")
    if census_sha256 and isinstance(recorded, str) and recorded != census_sha256:
        errs.append(f"proof.census_sha256 mismatch for {mid}")
    return errs


def _check_efforts(
    mid: str, model: Mapping[str, object], proof: Mapping[str, object],
    require_all: bool, efforts_missing: dict[str, list[str]],
) -> list[str]:
    missing = sorted(_str_set(model.get("efforts")) - _str_set(proof.get("efforts_proven")))
    if not missing:
        return []
    efforts_missing[mid] = missing
    return [f"efforts_missing for {mid}: {missing}"] if require_all else []


def _check_binary_hashes(
    mid: str, model: Mapping[str, object], catalog: Mapping[str, object],
    proof: Mapping[str, object], file_sha256: Callable[[str], str] | None,
) -> list[str]:
    """Сверяет SHA-256 бинарников, ключи которых явно присутствуют в proof."""
    if file_sha256 is None:
        return []
    checks = list(_BINARY_CHECKS)
    if _DROID_CHECK[1] in proof:
        checks.append(_DROID_CHECK)
    errs: list[str] = []
    for path_key, sha_key in checks:
        if sha_key not in proof:
            continue
        path = _resolve_binary_path(model, catalog, path_key)
        err = _verify_binary_sha(mid, sha_key, path, proof[sha_key], file_sha256)
        if err:
            errs.append(err)
    return errs


def _check_confirmed_model(
    mid: str, model: Mapping[str, object], catalog: Mapping[str, object], require_all: bool,
    efforts_missing: dict[str, list[str]], file_sha256: Callable[[str], str] | None, census_sha256: str,
) -> list[str]:
    images = _as_mapping(model.get("images"))
    proof = _as_mapping(images.get("proof"))
    errs = _check_proof_metadata(mid, images, proof, census_sha256)
    errs.extend(_check_efforts(mid, model, proof, require_all, efforts_missing))
    errs.extend(_check_binary_hashes(mid, model, catalog, proof, file_sha256))
    return errs


def _advertised_image_ids(parsed: Mapping[str, object]) -> list[str]:
    ids = [
        str(m["id"]) for m in _mapping_list(parsed.get("models"))
        if isinstance(m.get("id"), str) and "image" in _str_list(m.get("input"))
    ]
    return sorted(ids)


def _check_profiles(
    profiles: Mapping[str, Mapping[str, object] | None], confirmed: set[str], info: dict[str, object]
) -> list[str]:
    errs: list[str] = []
    for name, parsed in profiles.items():
        if parsed is None:
            continue
        advertised = _advertised_image_ids(parsed)
        info[f"advertised_{name}"] = advertised
        if set(advertised) != confirmed:
            errs.append(f"profile {name} advertised {advertised} != census confirmed {sorted(confirmed)}")
    return errs


def _index_models(models: Sequence[Mapping[str, object]]) -> dict[str, Mapping[str, object]]:
    result: dict[str, Mapping[str, object]] = {}
    for model in models:
        mid = model.get("id")
        if isinstance(mid, str) and mid:
            result[mid] = model
    return result


def _check_census_contracts(
    census: Mapping[str, object], catalog: Mapping[str, object], confirmed: set[str],
    models: Sequence[Mapping[str, object]], require_all: bool, census_sha256: str,
) -> list[str]:
    """Проверяет общие поля census: formats_proven, per_model, efforts_proven, census_sha256."""
    errs: list[str] = []
    if "formats_proven" in census and census["formats_proven"] is not None:
        required = _str_set(_as_mapping(catalog.get("image_limits")).get("types"))
        missing_fmts = sorted(required - _str_set(census["formats_proven"]))
        if missing_fmts:
            errs.append(f"census.formats_proven missing catalog image_limits.types: {missing_fmts}")
    per_model = census.get("per_model")
    if isinstance(per_model, Mapping):
        pm_map = cast("Mapping[str, object]", per_model)
        for mid in sorted(confirmed):
            missing = _as_mapping(pm_map.get(mid)).get("efforts_missing")
            if missing:
                errs.append(f"census per_model[{mid}].efforts_missing non-empty: {missing}")
    efforts_proven = census.get("efforts_proven")
    if require_all and isinstance(efforts_proven, Mapping):
        proven_map = cast("Mapping[str, object]", efforts_proven)
        model_map = _index_models(models)
        for mid in sorted(confirmed):
            if mid not in proven_map or mid not in model_map:
                continue
            declared = _str_set(model_map[mid].get("efforts"))
            proven = _str_set(proven_map[mid])
            if proven != declared:
                errs.append(f"census.efforts_proven mismatch for {mid}: {sorted(proven)} != {sorted(declared)}")
    if census_sha256 and "census_sha256" in census:
        recorded = census["census_sha256"]
        if not isinstance(recorded, str) or recorded != census_sha256:
            errs.append(f"census.census_sha256 mismatch: census={recorded!r} != expected={census_sha256}")
    return errs


def _collect_catalog_maps(models: Sequence[Mapping[str, object]]) -> tuple[dict[str, object], dict[str, bool]]:
    status_map: dict[str, object] = {}
    input_map: dict[str, bool] = {}
    for model in models:
        mid = model.get("id")
        if isinstance(mid, str) and mid:
            status_map[mid] = _as_mapping(model.get("images")).get("status")
            input_map[mid] = "image" in _str_list(model.get("input"))
    return status_map, input_map


def _check_catalog_models(
    models: Sequence[Mapping[str, object]], status_map: Mapping[str, object],
    input_map: Mapping[str, bool], catalog: Mapping[str, object], require_all: bool,
    efforts_missing: dict[str, list[str]], file_sha256: Callable[[str], str] | None, census_sha256: str,
) -> list[str]:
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
            _check_confirmed_model(mid, model, catalog, require_all, efforts_missing, file_sha256, census_sha256)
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
        errs.append(f"confirmed mismatch: fleet={sorted(fleet_confirmed)} != census={sorted(census_confirmed)}")
    if any(_as_mapping(m.get("images")).get("status") == "probe" for m in models):
        errs.append("probe status is forbidden in production catalog")
    if profiles is not None:
        errs.extend(_check_profiles(profiles, census_confirmed, info))
    raw_req = census.get("require_all_efforts", True)
    require_all = raw_req if isinstance(raw_req, bool) else True
    errs.extend(_check_census_contracts(census, catalog, census_confirmed, models, require_all, census_sha256))
    errs.extend(_check_catalog_models(models, status_map, input_map, catalog, require_all, efforts_missing, file_sha256, census_sha256))
    return errs, info
