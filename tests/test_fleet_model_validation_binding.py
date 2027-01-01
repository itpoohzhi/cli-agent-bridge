"""Регрессии expand-фазы привязки image-proof."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from core.delivery_methods import FLAT_PROOF_METHODS, IMPLEMENTED_METHODS
from core.fleet_model_validation import normalize_model, validate_proof
from core.image_proof_contract import compute_proof_binding_digest
from core.routing_contract import FleetViolation

_MODEL_ID = "binding-test-source"
_OTHER_MODEL_ID = "binding-test-destination"
_METHOD = min(method for method in FLAT_PROOF_METHODS if method in IMPLEMENTED_METHODS)
_FORMATS = ("image/png",)
_EFFORTS = ("off",)


def _v1_proof() -> dict[str, object]:
    return {
        "method": _METHOD,
        "impl_version": IMPLEMENTED_METHODS[_METHOD],
        "formats": list(_FORMATS),
        "efforts_proven": list(_EFFORTS),
        "verified_at": "2026-01-01",
        "binary_sha256": "a" * 64,
    }


def _v2_proof() -> dict[str, object]:
    return {
        **_v1_proof(),
        "model_id": _MODEL_ID,
        "native_binary_sha256": "b" * 64,
        "receipt_ref": "receipts/image-proof.json",
        "proof_binding_digest": compute_proof_binding_digest(_MODEL_ID, _METHOD, _FORMATS, _EFFORTS),
        "unsupported_formats": ["image/webp"],
    }


def _images(proof: Mapping[str, object]) -> dict[str, object]:
    return {"status": "confirmed", "method": _METHOD, "proof": proof}


def _assert_violation(reason: str, model_id: str, images: Mapping[str, object]) -> None:
    with pytest.raises(FleetViolation) as caught:
        validate_proof(model_id, images, _METHOD, _EFFORTS)
    expected = FleetViolation(reason, model_id)
    assert caught.value.args == expected.args
    assert str(caught.value) == str(expected)


def test_legacy_v1_proof_without_binding_is_valid() -> None:
    validate_proof(_MODEL_ID, _images(_v1_proof()), _METHOD, _EFFORTS)


def test_v2_proof_and_unsupported_formats_survive_normalization() -> None:
    proof = _v2_proof()
    expected_proof = proof.copy()
    images = _images(proof)
    images["unsupported_formats"] = ["image/gif"]
    normalized = normalize_model(
        {
            "efforts": list(_EFFORTS),
            "default_effort": _EFFORTS[0],
            "input": ["text", "image"],
            "images": images,
        },
        _MODEL_ID,
        schema=2,
        backends={"droid": {"enabled": True}},
        image_probe=False,
    )
    assert normalized is not None
    assert normalized["images"]["proof"] == expected_proof
    assert normalized["images"].get("unsupported_formats") == ["image/gif"]


def test_copying_proof_to_another_model_is_rejected() -> None:
    _assert_violation("model_id_mismatch", _OTHER_MODEL_ID, _images(_v2_proof()))


@pytest.mark.parametrize("scope", ["proof", "images"])
@pytest.mark.parametrize(
    "value",
    [["image/png"], ["application/pdf"], ["image/gif", 1], "image/gif", None],
    ids=["overlap", "non-image", "non-string-item", "not-a-list", "null"],
)
def test_conflicting_or_malformed_unsupported_formats(scope: str, value: object) -> None:
    proof = _v2_proof()
    images = _images(proof)
    (proof if scope == "proof" else images)["unsupported_formats"] = value
    _assert_violation("confirmed_proof_malformed", _MODEL_ID, images)


def test_invalid_native_binary_sha256_is_rejected() -> None:
    proof = _v2_proof()
    proof["native_binary_sha256"] = "not-a-sha256"
    _assert_violation("native_binary_sha_invalid", _MODEL_ID, _images(proof))


def test_incorrect_proof_binding_digest_is_rejected() -> None:
    proof = _v2_proof()
    proof["proof_binding_digest"] = compute_proof_binding_digest(
        _OTHER_MODEL_ID, _METHOD, _FORMATS, _EFFORTS,
    )
    _assert_violation("proof_binding_mismatch", _MODEL_ID, _images(proof))
