"""Привязка image-proof к модели и бинарникам: без сети, ожиданий и диска."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from core.delivery_methods import IMPLEMENTED_METHODS, RESIDENT_INLINE_METHODS
from core.image_proof import image_format_reason, image_proof_reason
from core.image_proof_contract import compute_proof_binding_digest

_WRAPPER = "/fake/wrapper"
_NATIVE = "/fake/native"
_WRAPPER_SHA = "a" * 64
_NATIVE_SHA = "b" * 64
_HASHES = {_WRAPPER: _WRAPPER_SHA, _NATIVE: _NATIVE_SHA}
_METHOD = next(m for m in sorted(RESIDENT_INLINE_METHODS) if m != "passthrough-image-url")


def _hash(path: str) -> str:
    if path not in _HASHES:
        raise OSError(path)
    return _HASHES[path]


def _proof(**extra: object) -> dict[str, object]:
    proof: dict[str, object] = {
        "method": _METHOD,
        "impl_version": IMPLEMENTED_METHODS[_METHOD],
        "formats": ["image/png"],
        "efforts_proven": ["high"],
        "binary_sha256": _WRAPPER_SHA,
    }
    proof.update(extra)
    return proof


def _fleet(native_block: str = "technical_ref", native_path: str = _NATIVE) -> dict[str, object]:
    backend: dict[str, dict[str, str]] = {"technical_ref": {"binary_path": _WRAPPER}}
    backend.setdefault(native_block, {})["native_binary_path"] = native_path
    return {"backends": {"codex": backend}, "image_limits": {"types": ["image/png"]}}


def _reason(
    proof: Mapping[str, object],
    fleet: Mapping[str, object] | None = None,
    model_id: str = "gpt-6.2-sol",
) -> str:
    model: dict[str, object] = {"id": model_id, "backend": "codex", "images": {"proof": proof}}
    return image_proof_reason(
        model,
        "high",
        fleet=_fleet() if fleet is None else fleet,
        file_sha256=_hash,
        method_impl_version=None,
    )


def test_legacy_v1_without_model_id_passes() -> None:
    assert _reason(_proof()) == ""


def test_foreign_model_id_is_rejected() -> None:
    assert _reason(_proof(model_id="gpt-6.1-sol")) == "model_id_mismatch"


def test_matching_model_id_with_digest_passes() -> None:
    digest = compute_proof_binding_digest("gpt-6.2-sol", _METHOD, ["image/png"], ["high"])
    proof = _proof(
        model_id="gpt-6.2-sol",
        native_binary_sha256=_NATIVE_SHA,
        proof_binding_digest=digest,
    )
    assert _reason(proof) == ""


@pytest.mark.parametrize("block", ["technical_ref", "fingerprint"])
def test_replaced_native_sha_is_rejected(block: str) -> None:
    proof = _proof(model_id="gpt-6.2-sol", native_binary_sha256="c" * 64)
    assert _reason(proof, _fleet(block)) == "native_binary_sha"


def test_unreadable_native_binary_is_rejected() -> None:
    proof = _proof(model_id="gpt-6.2-sol", native_binary_sha256=_NATIVE_SHA)
    fleet = _fleet(native_path="/fake/missing")
    assert _reason(proof, fleet) == "native_binary_sha"


def test_missing_native_path_with_declared_sha_is_rejected() -> None:
    proof = _proof(model_id="gpt-6.2-sol", native_binary_sha256=_NATIVE_SHA)
    fleet: dict[str, object] = {
        "backends": {"codex": {"technical_ref": {"binary_path": _WRAPPER}}},
        "image_limits": {"types": ["image/png"]},
    }
    assert _reason(proof, fleet) == "native_binary_sha"


@pytest.mark.parametrize("bad_sha", ["", "not-hex", "B" * 64, 123, None])
def test_invalid_native_sha_hex_is_rejected(bad_sha: object) -> None:
    proof = _proof(model_id="gpt-6.2-sol", native_binary_sha256=bad_sha)
    assert _reason(proof) == "native_binary_sha_invalid"


@pytest.mark.parametrize(
    ("mime", "expected"),
    [("image/gif", "format_unsupported"), ("image/png", "")],
)
def test_image_format_reason(mime: str, expected: str) -> None:
    model: dict[str, object] = {"images": {"unsupported_formats": ["image/gif"]}}
    assert image_format_reason(model, mime) == expected


def test_malformed_unsupported_formats_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(_images: Mapping[str, object], _mime: str) -> bool:
        raise ValueError("unsupported_formats must be a list")

    monkeypatch.setattr("core.image_proof.is_format_explicitly_unsupported", _raise)
    model: dict[str, object] = {"images": {"unsupported_formats": "image/gif"}}
    assert image_format_reason(model, "image/png") == "unsupported_formats_malformed"
