"""Fail-closed owner hashing, client X-Turn-Id namespace isolation, and snapshot redaction (OPEN-04 / B-12).

Operational contract for durable turn ownership across restarts and multi-worker deployments:
- Configure ``BRIDGE_TURN_OWNER_SALT`` with a shared high-entropy secret whenever persisted
  0600 turn snapshots must remain readable across process restarts or multiple worker processes.
- When ``BRIDGE_TURN_OWNER_SALT`` is unset, ``get_owner_salt_info()`` falls back to an ephemeral
  per-process 32-byte CSPRNG salt (dev/ephemeral mode) and emits a one-time WARNING with its
  non-secret ``salt_fingerprint``. Persisted snapshots created under a different salt remain
  strictly fail-closed (HTTP 403) and emit a structured ``turn_owner_salt_mismatch`` WARNING.
- ``salt_fingerprint`` / ``owner_salt_fingerprint`` are non-secret diagnostic identifiers ONLY
  and MUST NEVER be exposed in public GET / external snapshot responses.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

OWNER_SALT_ENV = "BRIDGE_TURN_OWNER_SALT"
_OWNER_DOMAIN_PREFIX = b"turn-owner-v1\x00"
_SALT_FP_PREFIX = b"turn-owner-salt-fp-v1\x00"
_OWNER_PREFIX_LEN = 12
_CLIENT_SUFFIX_MAX = 44
_REDACTED_OWNER_KEYS = frozenset(
    {"owner_token_hash", "owner_hash", "owner_salt_fingerprint"}
)
_SAFE_LOG_TOKEN_RE = re.compile(r"[^a-zA-Z0-9_:.-]")
_LOGGER = logging.getLogger(__name__)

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
_EPHEMERAL_WARNED_FINGERPRINTS: set[str] = set()


def _salt_fingerprint(salt: bytes) -> str:
    return hashlib.sha256(_SALT_FP_PREFIX + salt).hexdigest()[:12]


def _get_or_create_process_salt() -> bytes:
    with _PROCESS_SALT_LOCK:
        if not _PROCESS_SALT_STATE:
            _PROCESS_SALT_STATE.append(secrets.token_bytes(32))
        return _PROCESS_SALT_STATE[0]


def reset_process_owner_salt_state() -> None:
    """Reset process-local ephemeral salt and one-time warning state (test/restart hook)."""
    with _PROCESS_SALT_LOCK:
        _PROCESS_SALT_STATE.clear()
        _EPHEMERAL_WARNED_FINGERPRINTS.clear()


def _warn_ephemeral_salt_once(salt_fingerprint: str) -> bool:
    """Emit a one-time WARNING on ephemeral CSPRNG fallback (never logs raw salt)."""
    with _PROCESS_SALT_LOCK:
        if salt_fingerprint in _EPHEMERAL_WARNED_FINGERPRINTS:
            return False
        _EPHEMERAL_WARNED_FINGERPRINTS.add(salt_fingerprint)
    _LOGGER.warning(
        "turn_owner_salt_ephemeral salt_fingerprint=%s env=%s "
        "detail=configure_%s_for_persisted_snapshots_across_restarts_or_workers",
        salt_fingerprint,
        OWNER_SALT_ENV,
        OWNER_SALT_ENV,
        extra={
            "event": "turn_owner_salt_ephemeral",
            "salt_fingerprint": salt_fingerprint,
            "env": OWNER_SALT_ENV,
            "is_ephemeral": True,
        },
    )
    return True


def get_owner_salt_info(environ: Mapping[str, str] | None = None) -> OwnerSaltInfo:
    """Return configured durable env salt or ephemeral per-process CSPRNG fallback.

    Operational contract: ``BRIDGE_TURN_OWNER_SALT`` MUST be configured for persisted
    0600 snapshots across process restarts or multi-worker deployments. Without it,
    the per-process CSPRNG fallback is intentionally fail-closed (HTTP 403 on mismatch)
    and logs a one-time WARNING with the non-secret ``salt_fingerprint``.
    """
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
    fp = _salt_fingerprint(fallback)
    _warn_ephemeral_salt_once(fp)
    return OwnerSaltInfo(
        salt=fallback,
        source="process_csprng",
        salt_fingerprint=fp,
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
    """Return a copy of turn snapshot with owner_token_hash, owner_hash, and owner_salt_fingerprint stripped."""
    return {
        str(k): _redact_value(v)
        for k, v in payload.items()
        if str(k) not in _REDACTED_OWNER_KEYS
    }


def diagnose_snapshot_salt_mismatch(
    turn_id: str,
    snapshot: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> bool:
    """Emit structured WARNING when failed owner check coincides with a salt fingerprint mismatch."""
    raw_expected = snapshot.get("owner_salt_fingerprint")
    if not isinstance(raw_expected, str):
        return False
    expected_fp = _SAFE_LOG_TOKEN_RE.sub("_", raw_expected.strip())[:32]
    if not expected_fp:
        return False
    current = get_owner_salt_info(environ)
    if hmac.compare_digest(expected_fp, current.salt_fingerprint):
        return False
    safe_tid = _SAFE_LOG_TOKEN_RE.sub("_", str(turn_id).strip())[:64]
    msg = (
        f"turn_owner_salt_mismatch turn_id={safe_tid} "
        f"expected_salt_fingerprint={expected_fp} "
        f"current_salt_fingerprint={current.salt_fingerprint} "
        f"current_salt_source={current.source} "
        f"is_ephemeral={current.is_ephemeral}"
    )
    _LOGGER.warning(
        msg,
        extra={
            "event": "turn_owner_salt_mismatch",
            "turn_id": safe_tid,
            "expected_salt_fingerprint": expected_fp,
            "current_salt_fingerprint": current.salt_fingerprint,
            "current_salt_source": current.source,
            "is_ephemeral": current.is_ephemeral,
        },
    )
    if log_fn is not None:
        try:
            log_fn(msg)
        except Exception:  # noqa: BLE001
            pass
    return True
