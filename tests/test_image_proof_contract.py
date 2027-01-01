"""Unit-тесты чистого контракта image-proof (без сети, sleep и файловой системы)."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

import pytest

from core.image_proof_contract import (
    PROOF_SCHEMA_V2,
    compute_composite_sha256,
    compute_proof_binding_digest,
    is_format_explicitly_unsupported,
    is_sha256_hex,
    proof_binding_reason,
    unsupported_formats_of,
)

WRAPPER = "a" * 64
NATIVE = "b" * 64
OLD = "gpt-6.1-sol"
NEW = "gpt-6.2-sol"
FORMATS = ("image/png", "image/jpeg")
EFFORTS = ("low", "high")


def _v2_proof(model_id: str) -> dict[str, object]:
    composite = compute_composite_sha256(WRAPPER, NATIVE)
    digest = compute_proof_binding_digest(model_id, "canary", FORMATS, EFFORTS, composite)
    return {
        "model_id": model_id,
        "method": "canary",
        "formats": list(FORMATS),
        "efforts_proven": list(EFFORTS),
        "composite_sha256": composite,
        "native_binary_sha256": NATIVE,
        "proof_binding_digest": digest,
    }


def test_schema_version() -> None:
    assert PROOF_SCHEMA_V2 == 2


def test_valid_sha256_hex() -> None:
    assert is_sha256_hex("0123456789abcdef" * 4)


@pytest.mark.parametrize(
    "value",
    ["", "a" * 63, "a" * 65, "A" * 64, "g" * 64, "a" * 64 + "\n", None, 1, b"a" * 64],
)
def test_invalid_sha256_hex(value: object) -> None:
    assert not is_sha256_hex(value)


def test_composite_is_deterministic_and_ordered() -> None:
    expected = hashlib.sha256(f"{WRAPPER}:{NATIVE}".encode()).hexdigest()
    assert compute_composite_sha256(WRAPPER, NATIVE) == expected
    assert compute_composite_sha256(WRAPPER, NATIVE) == expected
    assert compute_composite_sha256(NATIVE, WRAPPER) != expected


@pytest.mark.parametrize(("wrapper", "native"), [("bad", NATIVE), (WRAPPER, "B" * 64)])
def test_composite_rejects_invalid_hex(wrapper: str, native: str) -> None:
    with pytest.raises(ValueError):
        _ = compute_composite_sha256(wrapper, native)


@pytest.mark.parametrize(
    ("model_id", "method", "formats", "efforts", "composite"),
    [
        (NEW, "canary", FORMATS, EFFORTS, ""),
        (OLD, "other", FORMATS, EFFORTS, ""),
        (OLD, "canary", ("image/png",), EFFORTS, ""),
        (OLD, "canary", FORMATS, ("low",), ""),
        (OLD, "canary", FORMATS, EFFORTS, WRAPPER),
    ],
)
def test_digest_is_sensitive_to_every_field(
    model_id: str,
    method: str,
    formats: Sequence[str],
    efforts: Sequence[str],
    composite: str,
) -> None:
    base = compute_proof_binding_digest(OLD, "canary", FORMATS, EFFORTS)
    changed = compute_proof_binding_digest(model_id, method, formats, efforts, composite)
    assert is_sha256_hex(changed)
    assert changed != base


def test_digest_ignores_forward_or_reverse_order() -> None:
    forward = compute_proof_binding_digest(OLD, "canary", FORMATS, EFFORTS)
    reverse = compute_proof_binding_digest(OLD, "canary", FORMATS[::-1], EFFORTS[::-1])
    assert forward == reverse


def test_legacy_v1_proof_is_accepted() -> None:
    assert proof_binding_reason(NEW, {"method": "canary"}) == ""
    legacy: dict[str, object] = {"native_binary_sha256": "bad", "proof_binding_digest": "bad"}
    assert proof_binding_reason(NEW, legacy) == ""


def test_matching_v2_proof_is_accepted() -> None:
    assert proof_binding_reason(OLD, {"model_id": OLD}) == ""
    assert proof_binding_reason(OLD, _v2_proof(OLD)) == ""


@pytest.mark.parametrize(("source", "target"), [(OLD, NEW), (NEW, OLD)])
def test_cross_model_copy_is_rejected_both_ways(source: str, target: str) -> None:
    proof = _v2_proof(source)
    assert proof_binding_reason(source, proof) == ""
    assert proof_binding_reason(target, proof) == "model_id_mismatch"


def test_relabeled_copy_fails_digest() -> None:
    proof = _v2_proof(OLD)
    proof["model_id"] = NEW
    assert proof_binding_reason(NEW, proof) == "proof_binding_mismatch"


@pytest.mark.parametrize("model_id", [None, 61, [OLD]])
def test_non_string_model_id_is_rejected(model_id: object) -> None:
    assert proof_binding_reason(OLD, {"model_id": model_id}) == "model_id_mismatch"


@pytest.mark.parametrize("native", ["", "B" * 64, "abc", None])
def test_invalid_native_sha_is_rejected(native: object) -> None:
    proof = _v2_proof(OLD)
    proof["native_binary_sha256"] = native
    assert proof_binding_reason(OLD, proof) == "native_binary_sha_invalid"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("method", "other"),
        ("method", 1),
        ("formats", ["image/png"]),
        ("formats", "image/png"),
        ("efforts_proven", ["low"]),
        ("efforts_proven", ["low", 1]),
        ("composite_sha256", "c" * 64),
        ("composite_sha256", None),
        ("proof_binding_digest", "0" * 64),
        ("proof_binding_digest", None),
    ],
)
def test_tampered_proof_field_is_rejected(field: str, value: object) -> None:
    proof = _v2_proof(OLD)
    proof[field] = value
    assert proof_binding_reason(OLD, proof) == "proof_binding_mismatch"


@pytest.mark.parametrize(
    "meta",
    [
        {"unsupported_formats": [" IMAGE/GIF "]},
        {"proof": {"unsupported_formats": ["image/gif"]}},
    ],
)
def test_declared_unsupported_format(meta: dict[str, object]) -> None:
    assert unsupported_formats_of(meta) == frozenset({"image/gif"})
    assert is_format_explicitly_unsupported(meta, " Image/GIF ")
    assert not is_format_explicitly_unsupported(meta, "image/png")


def test_top_level_list_takes_precedence() -> None:
    meta: dict[str, object] = {
        "unsupported_formats": [],
        "proof": {"unsupported_formats": ["image/gif"]},
    }
    assert unsupported_formats_of(meta) == frozenset()


@pytest.mark.parametrize(
    "meta",
    [
        {},
        {"model_id": OLD},
        {"proof": None},
        {"unsupported_formats": "image/gif"},
        {"unsupported_formats": [1, None, "  "]},
    ],
)
def test_missing_or_malformed_list_declares_nothing(meta: dict[str, object]) -> None:
    assert unsupported_formats_of(meta) == frozenset()
    assert not is_format_explicitly_unsupported(meta, "image/gif")
