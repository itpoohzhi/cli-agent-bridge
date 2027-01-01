"""Unit-тесты для core.image_census без сети, сна и файлового ввода-вывода."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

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
_WRAPPER_SHA = "a" * 64
_NATIVE_SHA = "b" * 64
_OTHER_SHA = "c" * 64
_CENSUS_SHA = "d" * 64
_COMPOSITE_SHA = compute_composite_sha256(_WRAPPER_SHA, _NATIVE_SHA)
_SHA_MAP = {_WRAPPER_PATH: _WRAPPER_SHA, _NATIVE_PATH: _NATIVE_SHA}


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
        "composite_sha256": composite_sha,
        "proof_binding_digest": compute_proof_binding_digest(
            model_id, method, formats, efforts, composite_sha
        ),
        "census_sha256": _CENSUS_SHA,
    }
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
        case.census,
        case.catalog,
        case.profiles,
        file_sha256=_fake_sha,
        census_sha256=_CENSUS_SHA,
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
    def _bad_native_sha(path: str) -> str:
        return _OTHER_SHA if path == _NATIVE_PATH else _SHA_MAP[path]
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_bad_native_sha)
    assert any("native_binary_sha256" in err for err in errs)


def test_binary_sha256_mismatch_fails() -> None:
    case = _build_case()
    def _bad_wrapper_sha(path: str) -> str:
        return _OTHER_SHA if path == _WRAPPER_PATH else _SHA_MAP[path]
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_bad_wrapper_sha)
    assert any("binary_sha256" in err for err in errs)


def test_formats_overlap_unsupported_formats_fails() -> None:
    case = _build_case()
    updated = _build_proof(
        "codex-vision",
        _METHOD_A,
        _IMPL_A,
        ["image/png", "image/gif"],
        ["low", "high"],
        composite_sha=_COMPOSITE_SHA,
        wrapper_sha=_WRAPPER_SHA,
        native_sha=_NATIVE_SHA,
    )
    case.codex_images["proof"] = updated
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("unsupported_formats" in err and "image/gif" in err for err in errs)


def test_confirmed_mismatch_with_census_fails() -> None:
    case = _build_case()
    case.census["confirmed"] = ["codex-vision"]
    errs, _ = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("confirmed mismatch" in err for err in errs)


def test_efforts_missing_respects_require_all_flag() -> None:
    case = _build_case()
    case.codex_images["proof"] = _build_proof(
        "codex-vision",
        _METHOD_A,
        _IMPL_A,
        ["image/png", "image/jpeg"],
        ["low"],
        composite_sha=_COMPOSITE_SHA,
        wrapper_sha=_WRAPPER_SHA,
        native_sha=_NATIVE_SHA,
    )
    errs, info = evaluate_image_census(case.census, case.catalog, file_sha256=_fake_sha)
    assert any("efforts_missing" in err for err in errs)
    assert info["efforts_missing"] == {"codex-vision": ["high"]}
    case.census["require_all_efforts"] = False
    errs_relaxed, info_relaxed = evaluate_image_census(
        case.census, case.catalog, file_sha256=_fake_sha
    )
    assert errs_relaxed == []
    assert info_relaxed["efforts_missing"] == {"codex-vision": ["high"]}


def test_profile_mismatch_and_impl_and_census_sha_fail() -> None:
    case = _build_case()
    case.profiles["main"] = {"models": [{"id": "codex-vision", "input": ["text", "image"]}]}
    case.codex_proof["impl_version"] = "__wrong__"
    errs, _ = evaluate_image_census(
        case.census,
        case.catalog,
        case.profiles,
        file_sha256=_fake_sha,
        census_sha256="f" * 64,
    )
    assert any("profile main" in err for err in errs)
    assert any("impl_version" in err for err in errs)
    assert any("census_sha256" in err for err in errs)
