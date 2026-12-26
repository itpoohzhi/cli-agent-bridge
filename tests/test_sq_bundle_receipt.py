"""Unit tests for the immutable SQ bundle receipt DTOs."""

from __future__ import annotations

import ast
import sys
from dataclasses import FrozenInstanceError, fields, replace
from pathlib import Path
from typing import cast

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.sq_bundle_receipt import (
    BundleIdentity,
    DurableReadback,
    OfferResult,
    RecoveryResult,
    RecoveryTicket,
    WriteReceipt,
    make_token,
    ticket_matches,
)

_ROOT = Path(__file__).resolve().parents[1]
_MODULE = _ROOT / "core" / "sq_bundle_receipt.py"
_DIGEST = bytes(range(32))


class _AlwaysEqual:
    """Token that claims equality with everything; only identity may count."""

    def __eq__(self, other: object) -> bool:
        return True

    def __hash__(self) -> int:
        return 0


def _identity() -> BundleIdentity:
    return BundleIdentity("default", "blue", "boot-1", 3, 7, 2, "seal-a")


def _receipt() -> WriteReceipt:
    return WriteReceipt(_identity(), 128, _DIGEST)


def _ticket() -> RecoveryTicket:
    return RecoveryTicket(make_token(), make_token(), _receipt())


def test_dtos_are_frozen_and_slotted() -> None:
    ticket = _ticket()
    dtos: tuple[BundleIdentity | WriteReceipt | RecoveryTicket | DurableReadback, ...]
    dtos = (_identity(), _receipt(), ticket, DurableReadback(ticket))
    for dto in dtos:
        assert not hasattr(dto, "__dict__")
        for field in fields(dto):
            with pytest.raises(FrozenInstanceError):
                setattr(dto, field.name, getattr(dto, field.name))


def test_identity_equality_covers_exactly_seven_fields() -> None:
    base = _identity()
    assert [field.name for field in fields(BundleIdentity)] == [
        "profile",
        "colour",
        "boot_id",
        "epoch",
        "seq",
        "fence_epoch",
        "seal",
    ]
    assert base == _identity()
    assert hash(base) == hash(_identity())
    variants = (
        replace(base, profile="other"),
        replace(base, colour="green"),
        replace(base, boot_id="boot-2"),
        replace(base, epoch=4),
        replace(base, seq=8),
        replace(base, fence_epoch=3),
        replace(base, seal="seal-b"),
    )
    assert len(variants) == len(fields(BundleIdentity))
    for variant in variants:
        assert variant != base


def test_write_receipt_accepts_empty_frame() -> None:
    assert WriteReceipt(_identity(), 0, _DIGEST).frame_size == 0


def test_write_receipt_rejects_negative_size() -> None:
    with pytest.raises(ValueError, match="frame_size"):
        _ = WriteReceipt(_identity(), -1, _DIGEST)


@pytest.mark.parametrize(
    "digest",
    [b"", bytes(31), bytes(33), bytearray(32), "a" * 32, None],
)
def test_write_receipt_rejects_bad_digest(digest: object) -> None:
    with pytest.raises(ValueError, match="frame_sha256"):
        _ = WriteReceipt(_identity(), 1, cast(bytes, digest))


def test_make_token_returns_distinct_objects() -> None:
    first, second = make_token(), make_token()
    assert first is not second
    assert first != second


def test_ticket_matches_same_tokens_and_equal_receipt() -> None:
    ticket = _ticket()
    rebuilt = RecoveryTicket(ticket.binding_token, ticket.attempt_token, _receipt())
    assert ticket_matches(ticket, rebuilt)
    assert ticket == rebuilt


def test_aba_tickets_with_identical_disk_fields_differ() -> None:
    first, second = _ticket(), _ticket()
    assert first.receipt == second.receipt
    assert first != second
    assert not ticket_matches(first, second)


def test_each_token_and_receipt_must_match() -> None:
    ticket = _ticket()
    other_receipt = replace(ticket.receipt, frame_size=129)
    mismatches = (
        replace(ticket, binding_token=make_token()),
        replace(ticket, attempt_token=make_token()),
        replace(ticket, receipt=other_receipt),
    )
    for mismatch in mismatches:
        assert not ticket_matches(ticket, mismatch)


def test_ticket_matches_uses_identity_not_token_equality() -> None:
    shared = make_token()
    for first, second in ((_AlwaysEqual(), _AlwaysEqual()),):
        assert not ticket_matches(
            RecoveryTicket(first, shared, _receipt()),
            RecoveryTicket(second, shared, _receipt()),
        )
        assert not ticket_matches(
            RecoveryTicket(shared, first, _receipt()),
            RecoveryTicket(shared, second, _receipt()),
        )


def test_result_enums_have_exact_members() -> None:
    assert [item.name for item in OfferResult] == ["ACCEPTED", "BUSY", "REJECTED"]
    assert [item.name for item in RecoveryResult] == [
        "ACKED",
        "MISSING",
        "INCOMPLETE",
        "MISMATCH",
        "CORRUPT",
        "LOCK_TIMEOUT",
        "IO_ERROR",
        "DIR_SYNC_FAILED",
        "STALE",
        "BUSY",
    ]


def test_module_imports_only_allowed_stdlib() -> None:
    tree = ast.parse(_MODULE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.add(node.module or "")
    assert imported <= {"__future__", "dataclasses", "enum"}


def test_owned_files_fit_line_budget() -> None:
    for path in (_MODULE, Path(__file__)):
        assert len(path.read_text(encoding="utf-8").splitlines()) <= 300


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
