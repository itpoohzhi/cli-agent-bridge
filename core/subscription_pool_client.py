"""Bounded JSON-RPC client for the local subscription lease service."""

from __future__ import annotations

import json
import math
import os
import re
import socket
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from core import runtime_env


class SubscriptionPoolError(RuntimeError):
    """Subscription pool operation failed."""


class PoolLeaseUnavailableError(SubscriptionPoolError):
    """A usable subscription lease could not be obtained."""


def redact_secrets(text: str, secrets: Sequence[str] = ()) -> str:
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            text = text.replace(secret, "<REDACTED>")
    text = re.sub(r"oc_sk_[A-Za-z0-9_-]{8,}", "<REDACTED>", text)
    return re.sub(r"""Bearer [^\s"']+""", "<REDACTED>", text)


@dataclass(frozen=True, slots=True)
class LeaseAcquisition:
    lease_id: str
    slot_id: str
    vendor_id: str
    account_id: str
    model_id: str
    session_id: str
    revision: int
    egress_profile_id: str
    expires_at: str
    secret_value: str

    def __repr__(self) -> str:
        values = (
            f"{field.name}={getattr(self, field.name)!r}"
            for field in fields(self) if field.name != "secret_value"
        )
        result = f"LeaseAcquisition({', '.join(values)}, secret_value='<REDACTED>')"
        return redact_secrets(result, (self.secret_value,))

    def __str__(self) -> str:
        return repr(self)


def _env_setting(name: str, default: str) -> str:
    reader = getattr(runtime_env, "get_hot_env_value", None)
    value = reader(name) if callable(reader) else None
    if value in (None, ""):
        value = os.environ.get(name)
    return str(value) if value not in (None, "") else default


@dataclass(frozen=True, slots=True)
class PoolClientConfig:
    socket_path: Path
    timeout_s: float
    max_line_bytes: int = 16384

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise PoolLeaseUnavailableError("pool_timeout_invalid")
        if self.max_line_bytes <= 0:
            raise PoolLeaseUnavailableError("pool_line_limit_invalid")

    @classmethod
    def from_env(cls) -> PoolClientConfig:
        try:
            return cls(
                socket_path=Path(_env_setting(
                    "BRIDGE_POOL_LEASE_SOCKET",
                    "~/.ai-subscription-pool/run/lease.sock",
                )).expanduser(),
                timeout_s=float(_env_setting("BRIDGE_POOL_LEASE_TIMEOUT_S", "2.0")),
                max_line_bytes=int(_env_setting(
                    "BRIDGE_POOL_LEASE_MAX_LINE_BYTES", "16384",
                )),
            )
        except (ValueError, OverflowError):
            raise PoolLeaseUnavailableError("pool_client_config_invalid") from None


def _required_text(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PoolLeaseUnavailableError("pool_descriptor_invalid")
    return value


def _acquisition(result: Mapping[str, object]) -> LeaseAcquisition:
    credential = result.get("credential")
    if not isinstance(credential, dict):
        raise PoolLeaseUnavailableError("pool_credential_missing")
    secret = credential.get("secret_value")
    if not isinstance(secret, str) or not secret.strip():
        raise PoolLeaseUnavailableError("pool_credential_missing")
    descriptor = result.get("descriptor")
    if not isinstance(descriptor, dict):
        raise PoolLeaseUnavailableError("pool_descriptor_invalid")
    descriptor = cast(dict[str, object], descriptor)
    revision = descriptor.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool):
        raise PoolLeaseUnavailableError("pool_descriptor_invalid")
    slot_id = _required_text(descriptor, "slot_id")
    account_id = descriptor.get("account_id") or slot_id
    if not isinstance(account_id, str):
        raise PoolLeaseUnavailableError("pool_descriptor_invalid")
    egress_raw = result.get("egress_profile_id")
    if not isinstance(egress_raw, str) or not egress_raw.strip():
        egress_raw = descriptor.get("egress_profile_id")
    if not isinstance(egress_raw, str) or not egress_raw.strip():
        raise PoolLeaseUnavailableError("pool_descriptor_invalid")
    return LeaseAcquisition(
        lease_id=_required_text(descriptor, "lease_id"),
        slot_id=slot_id,
        vendor_id=_required_text(descriptor, "vendor_id"),
        account_id=account_id,
        model_id=_required_text(descriptor, "model_id"),
        session_id=_required_text(descriptor, "session_id"),
        revision=revision,
        egress_profile_id=egress_raw,
        expires_at=_required_text(descriptor, "expires_at"),
        secret_value=secret,
    )


class SubscriptionPoolClient:
    def __init__(self, config: PoolClientConfig) -> None:
        self._config = config

    def _read_line(self, stream: socket.socket) -> bytes:
        data = bytearray()
        while len(data) <= self._config.max_line_bytes:
            chunk = stream.recv(min(4096, self._config.max_line_bytes + 1 - len(data)))
            if not chunk:
                raise PoolLeaseUnavailableError("pool_response_incomplete")
            data.extend(chunk)
            newline = data.find(b"\n")
            if 0 <= newline <= self._config.max_line_bytes:
                return bytes(data[:newline])
            if len(data) >= self._config.max_line_bytes:
                break
        raise PoolLeaseUnavailableError("pool_response_too_large")

    def _rpc(self, method: str, params: dict[str, object]) -> dict[str, object]:
        req_id = uuid.uuid4().hex
        request = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
                stream.settimeout(self._config.timeout_s)
                stream.connect(str(self._config.socket_path))
                stream.sendall((json.dumps(request) + "\n").encode("utf-8"))
                response = json.loads(self._read_line(stream))
        except (OSError, ValueError, TypeError) as exc:
            message = redact_secrets(f"pool_rpc_unavailable:{type(exc).__name__}")
            raise PoolLeaseUnavailableError(message) from None
        if not isinstance(response, dict):
            raise PoolLeaseUnavailableError("pool_response_invalid")
        if response.get("jsonrpc") != "2.0" or response.get("id") != req_id:
            raise PoolLeaseUnavailableError("pool_response_invalid")
        if "error" in response:
            raise PoolLeaseUnavailableError(redact_secrets("pool_rpc_error"))
        result = response.get("result")
        if not isinstance(result, dict):
            raise PoolLeaseUnavailableError("pool_result_invalid")
        return cast(dict[str, object], result)

    def acquire_lease(
        self, *, vendor_id: str, model_id: str, session_id: str,
        ttl_s: int, client: str = "cli-agent-bridge",
        egress_profile_id: str | None = None,
    ) -> LeaseAcquisition:
        result = self._rpc("acquire_lease", {
            "request_id": uuid.uuid4().hex,
            "vendor_id": vendor_id,
            "model_id": model_id,
            "session_id": session_id,
            "client": client,
            "operation_id": uuid.uuid4().hex,
            "ttl_s": ttl_s,
            "egress_profile_id": egress_profile_id,
            "pinned_slot_id": None,
        })
        return _acquisition(result)

    def report_outcome(
        self, lease: LeaseAcquisition, *, healthy: bool, scope: str,
        reason: str = "", retry_after: str | None = None,
    ) -> bool:
        targets = {
            "ACCOUNT": f"{lease.vendor_id}:{lease.account_id}",
            "MODEL": f"{lease.slot_id}:{lease.model_id}",
            "EGRESS": lease.egress_profile_id,
            "TRANSIENT": f"{lease.vendor_id}:{lease.account_id}",
        }
        if scope not in targets:
            raise SubscriptionPoolError("pool_outcome_scope_invalid")
        result = self._rpc("report_outcome", {
            "request_id": uuid.uuid4().hex,
            "lease_id": lease.lease_id,
            "session_id": lease.session_id,
            "revision": lease.revision,
            "healthy": healthy,
            "scope": scope,
            "target": targets[scope],
            "observed_at": datetime.now(UTC).isoformat(),
            "reason": redact_secrets(reason, (lease.secret_value,)),
            "retry_after": retry_after,
        })
        return bool(result.get("accepted"))
