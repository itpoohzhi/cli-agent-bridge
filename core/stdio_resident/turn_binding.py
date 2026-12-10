"""Immutable receipts and lease-scoped cancellation bindings."""

import hmac
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass

CancelBuilder = Callable[[Mapping[str, object]], bytes | None]


class TurnBindingError(RuntimeError):
    """The required turn binding is missing or stale."""


@dataclass(frozen=True, slots=True, repr=False)
class TurnBindingReceipt:
    lease_token: str
    session_id: str
    gateway_kind: str
    gateway_epoch: int
    has_cancel_builder: bool

    def __repr__(self) -> str:
        return (
            "TurnBindingReceipt("
            "lease_token=<redacted>, session_id=<redacted>, "
            f"gateway_kind={self.gateway_kind!r}, "
            f"gateway_epoch={self.gateway_epoch!r}, "
            f"has_cancel_builder={self.has_cancel_builder!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class ScopedCancelBinding:
    lease_token: str
    session_id: str
    builder: CancelBuilder

    def dispatch(
        self,
        turn_ctx: Mapping[str, object],
        *,
        active_lease_token: str,
    ) -> bytes | None:
        if not active_lease_token or not hmac.compare_digest(
            self.lease_token, active_lease_token
        ):
            return None
        return self.builder(turn_ctx)

    def __repr__(self) -> str:
        return (
            "ScopedCancelBinding("
            "lease_token=<redacted>, session_id=<redacted>, builder=<callable>)"
        )


def mint_lease_token() -> str:
    return secrets.token_hex(16)


def verify_binding_receipt(
    receipt: TurnBindingReceipt | None,
    *,
    mcp_active: bool,
    expected_lease_token: str,
    expected_gateway_epoch: int,
) -> bool:
    if receipt is None or not expected_lease_token:
        return False
    if not hmac.compare_digest(receipt.lease_token, expected_lease_token):
        return False
    if receipt.gateway_epoch != expected_gateway_epoch:
        return False
    if mcp_active and (
        not receipt.has_cancel_builder
        or not receipt.session_id.strip()
        or receipt.gateway_epoch <= 0
    ):
        return False
    return True


def require_valid_binding(
    receipt: TurnBindingReceipt | None,
    *,
    mcp_active: bool,
    expected_lease_token: str,
    expected_gateway_epoch: int,
) -> TurnBindingReceipt:
    valid = verify_binding_receipt(
        receipt,
        mcp_active=mcp_active,
        expected_lease_token=expected_lease_token,
        expected_gateway_epoch=expected_gateway_epoch,
    )
    if not valid or receipt is None:
        raise TurnBindingError("missing_or_stale_turn_binding")
    return receipt
