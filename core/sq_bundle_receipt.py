"""Immutable bundle identity and recovery receipt DTOs for SQ auto-recovery.

Stdlib-only leaf module: it must not import other ``core`` modules.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

_SHA256_DIGEST_SIZE = 32


def _is_sha256_digest(value: object) -> bool:
    return isinstance(value, bytes) and len(value) == _SHA256_DIGEST_SIZE


@dataclass(frozen=True, slots=True)
class BundleIdentity:
    """Exact identity of one bundle write; equality covers all seven fields."""

    profile: str
    colour: str
    boot_id: str
    epoch: int
    seq: int
    fence_epoch: int
    seal: str


@dataclass(frozen=True, slots=True)
class WriteReceipt:
    """Expected on-disk frame of one write: identity, byte length and SHA-256."""

    identity: BundleIdentity
    frame_size: int
    frame_sha256: bytes

    def __post_init__(self) -> None:
        if self.frame_size < 0:
            raise ValueError("frame_size must be >= 0")
        if not _is_sha256_digest(self.frame_sha256):
            raise ValueError("frame_sha256 must be a 32-byte bytes digest")


@dataclass(frozen=True, slots=True)
class RecoveryTicket:
    """One recovery attempt for an unknown commit.

    The opaque tokens are matched by object identity, so a ticket from an old
    binding or attempt never matches, even if the disk fields repeat (ABA).
    """

    binding_token: object
    attempt_token: object
    receipt: WriteReceipt


@dataclass(frozen=True, slots=True)
class DurableReadback:
    """Proof that the ticketed frame was read back and made durable."""

    ticket: RecoveryTicket


class OfferResult(Enum):
    """Outcome of offering a bundle to the storage queue."""

    ACCEPTED = auto()
    BUSY = auto()
    REJECTED = auto()


class RecoveryResult(Enum):
    """Outcome of one attempt to verify and acknowledge an unknown commit."""

    ACKED = auto()
    MISSING = auto()
    INCOMPLETE = auto()
    MISMATCH = auto()
    CORRUPT = auto()
    LOCK_TIMEOUT = auto()
    IO_ERROR = auto()
    DIR_SYNC_FAILED = auto()
    STALE = auto()
    BUSY = auto()


def make_token() -> object:
    """Return a fresh opaque token that is equal only to itself."""
    return object()


def ticket_matches(expected: RecoveryTicket, actual: RecoveryTicket) -> bool:
    """Check token identity and receipt equality of two tickets."""
    return (
        expected.binding_token is actual.binding_token
        and expected.attempt_token is actual.attempt_token
        and expected.receipt == actual.receipt
    )
