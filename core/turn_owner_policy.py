"""Fail-closed owner hashing, client X-Turn-Id namespace isolation, and snapshot redaction (OPEN-04 / B-12)."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

OWNER_SALT_ENV = "BRIDGE_TURN_OWNER_SALT"
_OWNER_DOMAIN_PREFIX = b"turn-owner-v1\x00"
_SALT_FP_PREFIX = b"turn-owner-salt-fp-v1\x00"
_OWNER_PREFIX_LEN = 12
_CLIENT_SUFFIX_MAX = 44
_REDACTED_OWNER_KEYS = frozenset({"owner_token_hash", "owner_hash"})

RAW_TURN_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
CLIENT_TURN_ID_RE = re.compile(r"^client:([0-9a-f]{12}):([a-zA-Z0-9_-]{1,44})$")
SERVER_TURN_ID_RE = re.compile(r"^srv:[a-zA-Z0-9_-]{1,59}$")
TURN_ID_RE = re.compile(
    r"^(?:client:[0-9a-f]{12}:[a-zA-Z0-9_-]{1,44}|srv:[a-zA-Z0-9_-]{1,59}|[a-zA-Z0-9_-]{1,64})$"
)


@dataclass(frozen=True, slots=True)
class OwnerSaltInfo:
    """Server-side salt material with observable non-secret metadata."""

    salt: bytes
    source: str
    salt_fingerprint: str
    salt_len: int
    is_ephemeral: bool

    def __repr__(self) -> str:
        return (
            f"OwnerSaltInfo(source={self.source!r}, "
            f"salt_fingerprint={self.salt_fingerprint!r}, "
            f"salt_len={self.salt_len}, is_ephemeral={self.is_ephemeral})"
        )


_PROCESS_SALT_LOCK = threading.Lock()
_PROCESS_SALT_STATE: list[bytes] = []


def _salt_fingerprint(salt: bytes) -> str:
    return hashlib.sha256(_SALT_FP_PREFIX + salt).hexdigest()[:12]


def _get_or_create_process_salt() -> bytes:
    with _PROCESS_SALT_LOCK:
        if not _PROCESS_SALT_STATE:
            _PROCESS_SALT_STATE.append(secrets.token_bytes(32))
        return _PROCESS_SALT_STATE[0]


def get_owner_salt_info(environ: Mapping[str, str] | None = None) -> OwnerSaltInfo:
    """Return configured server-side salt or explicit per-process CSPRNG fallback."""
    env = os.environ if environ is None else environ
    configured = str(env.get(OWNER_SALT_ENV, "")).strip()
    if configured:
        raw = configured.encode("utf-8")
        return OwnerSaltInfo(
            salt=raw,
            source="env",
            salt_fingerprint=_salt_fingerprint(raw),
            salt_len=len(raw),
            is_ephemeral=False,
        )
    fallback = _get_or_create_process_salt()
    return OwnerSaltInfo(
        salt=fallback,
        source="process_csprng",
        salt_fingerprint=_salt_fingerprint(fallback),
        salt_len=len(fallback),
        is_ephemeral=True,
    )


def compute_owner_hash(token: str, salt: bytes) -> str:
    """Compute salted HMAC-SHA256 owner hash; rejects empty salt and returns '' for blank token."""
    if not isinstance(salt, (bytes, bytearray)) or len(salt) == 0:
        raise ValueError("owner salt must be non-empty bytes")
    if not isinstance(token, str):
        return ""
    cleaned = token.strip()
    if not cleaned:
        return ""
    return hmac.new(
        bytes(salt),
        _OWNER_DOMAIN_PREFIX + cleaned.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def hash_owner_token(
    token_or_peer: str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Hash owner token using server-side salt (env or per-process CSPRNG fallback)."""
    if not isinstance(token_or_peer, str) or not token_or_peer.strip():
        return ""
    info = get_owner_salt_info(environ)
    return compute_owner_hash(token_or_peer, info.salt)


def owner_mismatch(
    stored_owner_hash: str | None,
    caller_owner_hash: str | None,
) -> bool:
    """Strict fail-closed owner comparison: missing/empty stored or caller hash always returns True."""
    if not isinstance(stored_owner_hash, str) or not isinstance(caller_owner_hash, str):
        return True
    stored = stored_owner_hash.strip()
    caller = caller_owner_hash.strip()
    if not stored or not caller:
        return True
    return not hmac.compare_digest(stored.encode("utf-8"), caller.encode("utf-8"))


def validate_turn_id(turn_id: Any) -> bool:
    """Validate raw or namespaced turn_id against strict anti-traversal regex (<= 64 chars)."""
    return (
        isinstance(turn_id, str)
        and len(turn_id) <= 64
        and bool(TURN_ID_RE.fullmatch(turn_id))
    )


def generate_server_turn_id() -> str:
    """Generate a server-namespaced turn ID (`srv:<uuid>`)."""
    return f"srv:{uuid.uuid4().hex}"


def _owner_prefix(owner_hash: str) -> str:
    return hashlib.sha256(owner_hash.encode("utf-8")).hexdigest()[:_OWNER_PREFIX_LEN]


def _bound_client_suffix(raw_id: str) -> str:
    if len(raw_id) <= _CLIENT_SUFFIX_MAX:
        return raw_id
    digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:8]
    return f"{raw_id[:35]}_{digest}"


def _qualify_existing_client_id(raw_turn_id: str, prefix: str) -> str:
    match = CLIENT_TURN_ID_RE.fullmatch(raw_turn_id)
    if match is None:
        raise ValueError(f"Invalid qualified turn_id: {raw_turn_id!r}")
    if not hmac.compare_digest(match.group(1), prefix):
        raise PermissionError("turn_id belongs to another owner namespace")
    return raw_turn_id


def qualify_turn_id(raw_turn_id: str | None, owner_hash: str | None) -> str:
    """Map client X-Turn-Id into owner-isolated `client:<owner_prefix>:<sanitized>` or server `srv:<uuid>`."""
    if raw_turn_id is None or raw_turn_id == "":
        return generate_server_turn_id()
    if not isinstance(raw_turn_id, str):
        raise ValueError(f"Invalid turn_id: {raw_turn_id!r}")
    if not isinstance(owner_hash, str) or not owner_hash.strip():
        raise PermissionError("owner_hash is required to qualify client turn_id")
    prefix = _owner_prefix(owner_hash.strip())
    if raw_turn_id.startswith("srv:"):
        raise ValueError("client cannot claim server turn_id namespace")
    if raw_turn_id.startswith("client:"):
        return _qualify_existing_client_id(raw_turn_id, prefix)
    if not RAW_TURN_ID_RE.fullmatch(raw_turn_id):
        raise ValueError(f"Invalid turn_id: {raw_turn_id!r}")
    return f"client:{prefix}:{_bound_client_suffix(raw_turn_id)}"


def _redact_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): _redact_value(v)
            for k, v in value.items()
            if str(k) not in _REDACTED_OWNER_KEYS
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def redact_turn_snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of turn snapshot with owner_token_hash and owner_hash stripped."""
    return {
        str(k): _redact_value(v)
        for k, v in payload.items()
        if str(k) not in _REDACTED_OWNER_KEYS
    }
