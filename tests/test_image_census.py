"""Unit-тесты для core.image_census без сети, сна и файлового ввода-вывода."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import pytest

from core.delivery_methods import IMPLEMENTED_METHODS
from core.image_census import evaluate_image_census
from core.image_proof_contract import (
    compute_composite_sha256,
    compute_proof_binding_digest,
)

_METHODS = tuple(IMPLEMENTED_METHODS.items())
_METHOD_A, _IMPL_A = _METHODS[0]
_METHOD_B, _IMPL_B = _METHODS[1] if len(_METHODS) > 1 else (_METHOD_A, _IMPL_A)

_WRAPPER_PATH = "/opt/codex/bin/codex"
_NATIVE_PATH = "/opt/codex/bin/codex-native"
_DROID_PATH = "/opt/droid/bin/droid"
_WRAPPER_SHA = "a" * 64
_NATIVE_SHA = "b" * 64
_OTHER_SHA = "c" * 64
_CENSUS_SHA = "d" * 64
_COMPOSITE_SHA = compute_composite_sha256(_WRAPPER_SHA, _NATIVE_SHA)
_SHA_MAP = {_WRAPPER_PATH: _WRAPPER_SHA, _NATIVE_PATH: _NATIVE_SHA, _DROID_PATH: _OTHER_SHA}


def _fake_sha(path: str) -> str:
    return _SHA_MAP[path]


def _build_proof(
    model_id: str,
    method: str,
    impl_version: object,
    formats: list[str],
    efforts: list[str],
    composite_sha: str = "",
    wrapper_sha: str = "",
    native_sha: str = "",
) -> dict[str, object]:
    proof: dict[str, object] = {
        "model_id": model_id,
        "method": method,
        "impl_version": impl_version,
        "formats": formats,
        "efforts_proven": efforts,
        "proof_binding_digest": compute_proof_binding_digest(
            model_id, method, formats, efforts, composite_sha
        ),
        "census_sha256": _CENSUS_SHA,
    }
    if composite_sha:
        proof["composite_sha256"] = composite_sha
    if wrapper_sha:
        proof["binary_sha256"] = wrapper_sha
    if native_sha:
        proof["native_binary_sha256"] = native_sha
    return proof


@dataclass
class _Case:
    census: dict[str, object]
    catalog: dict[str, object]
    profiles: dict[str, Mapping[str, object] | None]
    models: list[dict[str, object]]
    codex_images: dict[str, object]
    codex_proof: dict[str, object]
    passthrough_proof: dict[str, object]


def _build_case() -> _Case:
    codex_proof = _build_proof(
        "codex-vision",
        _METHOD_A,
        _IMPL_A,
        ["image/png", "image/jpeg"],
        ["low", "high"],
        composite_sha=_COMPOSITE_SHA,
        wrapper_sha=_WRAPPER_SHA,
        native_sha=_NATIVE_SHA,
    )
    codex_images: dict[str, object] = {
        "status": "confirmed",
        "unsupported_formats": ["image/gif"],
        "proof": codex_proof,
    }
    passthrough_proof = _build_proof(
        "passthrough-mm",
        _METHOD_B,
        _IMPL_B,
        ["image/png"],
        ["medium"],
    )
    passthrough_images: dict[str, object] = {
        "status": "confirmed",
        "unsupported_formats": ["image/svg+xml"],
        "proof": passthrough_proof,
    }
    models: list[dict[str, object]] = [
        {
            "id": "codex-vision",
            "backend": "codex",
            "input": ["text", "image"],
            "efforts": ["low", "high"],
            "images": codex_images,
        },
        {
            "id": "passthrough-mm",
            "backend": "generic-api",
            "input": ["text", "image"],
            "efforts": ["medium"],
            "images": passthrough_images,
        },
    ]
    catalog: dict[str, object] = {
        "backends": {
            "codex": {
                "fingerprint": {
                    "binary_path": _WRAPPER_PATH,
                    "native_binary_path": _NATIVE_PATH,
                }
            },
            "generic-api": {"transport": "passthrough"},
        },
        "models": models,
    }
    census: dict[str, object] = {"confirmed": ["codex-vision", "passthrough-mm"]}
    profiles: dict[str, Mapping[str, object] | None] = {
        "main": {
            "models": [
                {"id": "codex-vision", "input": ["text", "image"]},
                {"id": "passthrough-mm", "input": ["text", "image"]},
            ]
        }
    }
    return _Case(
        census=census,
        catalog=catalog,
        profiles=profiles,
        models=models,
        codex_images=codex_images,
        codex_proof=codex_proof,
        passthrough_proof=passthrough_proof,
    )


def test_valid_provider_agnostic_catalog_passes() -> None:
    case = _build_case()
    errs, info = evaluate_image_census(
        case.census, case.catalog, case.profiles, file_sha256=_fake_sha, census_sha256=_CENSUS_SHA
    )
    assert errs == []
    assert info["fleet_confirmed"] == ["codex-vision", "passthrough-mm"]
    assert info["census_confirmed"] == ["codex-vision", "passthrough-mm"]
    assert info["efforts_missing"] == {}
    assert info["advertised_main"] == ["codex-vision", "passthrough-mm"]


def test_probe_in_catalog_fails() -> None:
    case = _build_case()
    case.models.append({"id": "probe-model", "input": ["text"], "images": {"status": "probe"}})
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("probe" in err for err in errs)


def test_input_image_without_confirmed_fails() -> None:
    case = _build_case()
    case.models.append(
        {"id": "unproven-mm", "input": ["text", "image"], "images": {"status": "untested"}}
    )
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("input image without confirmed" in err for err in errs)


def test_cross_model_id_mismatch_fails() -> None:
    case = _build_case()
    case.passthrough_proof["model_id"] = "codex-vision"
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("model_id_mismatch" in err for err in errs)


def test_native_binary_sha256_mismatch_fails() -> None:
    case = _build_case()
    errs, _ = evaluate_image_census(
        case.census, case.catalog,
        file_sha256=lambda p: _OTHER_SHA if p == _NATIVE_PATH else _SHA_MAP[p],
    )
    assert any("native_binary_sha256" in err for err in errs)


def test_binary_sha256_mismatch_fails() -> None:
    case = _build_case()
    errs, _ = evaluate_image_census(
        case.census, case.catalog,
        file_sha256=lambda p: _OTHER_SHA if p == _WRAPPER_PATH else _SHA_MAP[p],
    )
    assert any("binary_sha256" in err for err in errs)


def test_missing_native_binary_path_with_declared_sha_fails() -> None:
    case = _build_case()
    case.catalog["backends"] = {
        "codex": {"technical_ref": {"binary_path": _WRAPPER_PATH}},
        "generic-api": {"transport": "passthrough"},
    }
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("native_binary_sha256 path missing" in err for err in errs)


@pytest.mark.parametrize("bad_sha", ["", "   ", None, 123])
def test_empty_or_non_string_binary_sha_fails(bad_sha: object) -> None:
    case = _build_case()
    case.codex_proof["native_binary_sha256"] = bad_sha
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("native_binary_sha256 missing or invalid" in err for err in errs)


def test_droid_binary_sha256_checked_only_when_declared() -> None:
    case = _build_case()
    case.codex_proof["droid_binary_sha256"] = _OTHER_SHA
    errs_missing, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("droid_binary_sha256 path missing" in err for err in errs_missing)
    case.catalog["backends"] = {
        "codex": {
            "technical_ref": {
                "binary_path": _WRAPPER_PATH,
                "native_binary_path": _NATIVE_PATH,
                "droid_binary_path": _DROID_PATH,
            }
        },
        "generic-api": {"transport": "passthrough"},
    }
    errs_ok, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert errs_ok == []


def test_resolve_binary_path_prefers_technical_ref_over_fingerprint() -> None:
    case = _build_case()
    tech_wrapper = "/tech/codex"
    sha_map = {tech_wrapper: _WRAPPER_SHA, _WRAPPER_PATH: _OTHER_SHA, _NATIVE_PATH: _NATIVE_SHA}
    case.catalog["backends"] = {
        "codex": {
            "technical_ref": {"binary_path": tech_wrapper, "native_binary_path": _NATIVE_PATH},
            "fingerprint": {"binary_path": _WRAPPER_PATH, "native_binary_path": _NATIVE_PATH},
        },
        "generic-api": {"transport": "passthrough"},
    }
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=lambda p: sha_map[p])
    assert errs == []


def test_formats_overlap_unsupported_formats_fails() -> None:
    case = _build_case()
    case.codex_images["proof"] = _build_proof(
        "codex-vision", _METHOD_A, _IMPL_A, ["image/png", "image/gif"], ["low", "high"],
        composite_sha=_COMPOSITE_SHA, wrapper_sha=_WRAPPER_SHA, native_sha=_NATIVE_SHA,
    )
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("unsupported_formats" in err and "image/gif" in err for err in errs)


def test_malformed_unsupported_formats_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _build_case()

    def _raise(_images: Mapping[str, object]) -> frozenset[str]:
        raise ValueError("must be list of strings")

    monkeypatch.setattr("core.image_census.unsupported_formats_of", _raise)
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("unsupported_formats malformed for codex-vision: must be list of strings" in err for err in errs)


def test_confirmed_mismatch_with_census_fails() -> None:
    case = _build_case()
    case.census["confirmed"] = ["codex-vision"]
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("confirmed mismatch" in err for err in errs)


def test_efforts_missing_respects_require_all_flag() -> None:
    case = _build_case()
    case.codex_images["proof"] = _build_proof(
        "codex-vision", _METHOD_A, _IMPL_A, ["image/png", "image/jpeg"], ["low"],
        composite_sha=_COMPOSITE_SHA, wrapper_sha=_WRAPPER_SHA, native_sha=_NATIVE_SHA,
    )
    errs, info = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("efforts_missing" in err for err in errs)
    assert info["efforts_missing"] == {"codex-vision": ["high"]}
    case.census["require_all_efforts"] = False
    errs_relaxed, info_relaxed = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert errs_relaxed == []
    assert info_relaxed["efforts_missing"] == {"codex-vision": ["high"]}


def test_profile_mismatch_and_impl_and_census_sha_fail() -> None:
    case = _build_case()
    case.profiles["main"] = {"models": [{"id": "codex-vision", "input": ["text", "image"]}]}
    case.codex_proof["impl_version"] = "__wrong__"
    errs, _ = evaluate_image_census(
        case.census, case.catalog, case.profiles, file_sha256=_fake_sha, census_sha256="f" * 64
    )
    assert any("profile main" in err for err in errs)
    assert any("impl_version" in err for err in errs)
    assert any("census_sha256" in err for err in errs)


def test_catalog_image_limits_types_not_covered_by_census_formats_proven_fails() -> None:
    case = _build_case()
    case.catalog["image_limits"] = {"types": ["image/png", "image/webp"]}
    case.census["formats_proven"] = ["image/png"]
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("formats_proven" in err and "image/webp" in err for err in errs)


def test_per_model_efforts_missing_fails() -> None:
    case = _build_case()
    case.census["per_model"] = {"codex-vision": {"efforts_missing": ["high"]}}
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("per_model[codex-vision].efforts_missing" in err for err in errs)


def test_census_efforts_proven_mismatch_fails() -> None:
    case = _build_case()
    case.census["efforts_proven"] = {"codex-vision": ["low"]}
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("census.efforts_proven mismatch for codex-vision" in err for err in errs)
    case.census["require_all_efforts"] = False
    errs_relaxed, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert errs_relaxed == []


def test_census_level_sha256_mismatch_fails() -> None:
    case = _build_case()
    case.census["census_sha256"] = _OTHER_SHA
    errs, _ = evaluate_image_census(
        case.census, case.catalog, file_sha256=_fake_sha, census_sha256=_CENSUS_SHA
    )
    assert any("census.census_sha256 mismatch" in err for err in errs)
