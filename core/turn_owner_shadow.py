from __future__ import annotations

import base64
import hashlib
import hmac
import os
import sys
import threading
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Final, Mapping

from core.wave2_flags import (
    FLAG_MUSE_OWNER_LEGACY_GRACE,
    FLAG_MUSE_OWNER_POLICY_V2,
    grace_enabled,
    resolved_mode,
)

OWNER_HASH_ALG_V2: Final[str] = "hmac-sha256-v1"
OWNER_FMT_V2: Final[str] = "v2"
OWNER_SALT_ENV: Final[str] = "BRIDGE_TURN_OWNER_SALT"


def compute_owner_hmac_v2(token: str, salt: bytes) -> str:
    if not salt:
        raise ValueError("owner salt required")
    digest = hmac.new(
        key=salt, msg=token.encode("utf-8"), digestmod=hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def legacy_owner_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def validate_owner_secret_preimage(secret: object) -> str | None:
    if isinstance(secret, str) and 16 <= len(secret) <= 128:
        return secret
    return None


@dataclass(frozen=True, slots=True)
class OwnerCheckDecision:
    allowed: bool
    http_status: int
    error_code: str = ""
    read_only: bool = False
    upgraded: bool = False
    reason: str = ""


class OwnerPolicyMetrics:
    _NAMES: Final = (
        "owner_salt_unavailable_total",
        "owner_unsalted_accept_total",
        "owner_migration_unverifiable_total",
        "owner_marker_lost_total",
        "shadow_divergence_total",
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts = {name: 0 for name in self._NAMES}

    def bump(self, name: str) -> None:
        with self._lock:
            self._counts[name] += 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def reset(self) -> None:
        with self._lock:
            self._counts = {name: 0 for name in self._NAMES}

    def __getattr__(self, name: str) -> int:
        if name in self._NAMES:
            return self.snapshot()[name]
        raise AttributeError(name)


@lru_cache(maxsize=1)
def get_metrics() -> OwnerPolicyMetrics:
    return OwnerPolicyMetrics()


def require_salt_for_enforce(env: Mapping[str, str] | None = None) -> bytes:
    source = os.environ if env is None else env
    value = source.get(OWNER_SALT_ENV, "")
    if not value:
        sys.stderr.write(
            "owner_policy_error: BRIDGE_TURN_OWNER_SALT is required in enforce mode\n"
        )
        raise SystemExit(78)
    return value.encode("utf-8")


def _safe_digest_eq(candidate: object, expected: str) -> bool:
    return isinstance(candidate, str) and candidate.isascii() and hmac.compare_digest(candidate, expected)


def _legacy_decision(stored: dict[str, Any], caller_token: str) -> OwnerCheckDecision:
    expected = str(stored.get("owner_hash") or "")
    actual = legacy_owner_sha256(caller_token)
    if expected and _safe_digest_eq(expected, actual):
        return OwnerCheckDecision(True, 200)
    return OwnerCheckDecision(False, 403, "owner_mismatch")


def _shadow_decision(
    stored: dict[str, Any], caller_token: str, env: Mapping[str, str] | None
) -> OwnerCheckDecision:
    decision = _legacy_decision(stored, caller_token)
    source = os.environ if env is None else env
    raw_salt = source.get(OWNER_SALT_ENV, "")
    if not raw_salt:
        get_metrics().bump("owner_salt_unavailable_total")
        sys.stderr.write(
            "owner_policy_warning: BRIDGE_TURN_OWNER_SALT unavailable in shadow mode\n"
        )
        return decision
    actual = compute_owner_hmac_v2(caller_token, raw_salt.encode("utf-8"))
    v2_ok = _safe_digest_eq(stored.get("owner_hash_v2"), actual)
    if v2_ok != decision.allowed:
        get_metrics().bump("shadow_divergence_total")
    return decision


def _deny_for_state(turn_state: str, reason: str = "") -> OwnerCheckDecision:
    status = 409 if turn_state == "RUNNING_ATTACHED" else 403
    code = "turn_in_flight" if status == 409 else "owner_mismatch"
    return OwnerCheckDecision(False, status, code, reason=reason)


def _enforce_v2_record(
    turn_state: str, stored: dict[str, Any], caller_token: str, salt: bytes
) -> OwnerCheckDecision:
    actual = compute_owner_hmac_v2(caller_token, salt)
    if _safe_digest_eq(stored.get("owner_hash_v2"), actual):
        return OwnerCheckDecision(True, 200)
    return _deny_for_state(turn_state)


def _enforce_legacy_grace(
    stored: dict[str, Any], caller_token: str, salt: bytes
) -> OwnerCheckDecision:
    expected = str(stored.get("owner_hash") or "")
    if not _safe_digest_eq(expected, legacy_owner_sha256(caller_token)):
        return OwnerCheckDecision(False, 403, "owner_mismatch")
    get_metrics().bump("owner_unsalted_accept_total")
    stored["owner_hash_v2"] = compute_owner_hmac_v2(caller_token, salt)
    stored["owner_hash_alg"] = OWNER_HASH_ALG_V2
    stored["owner_fmt"] = OWNER_FMT_V2
    return OwnerCheckDecision(True, 200, read_only=True, upgraded=True)


def _enforce_decision(
    turn_state: str,
    stored: dict[str, Any],
    caller_token: str,
    intent: str,
    env: Mapping[str, str] | None,
) -> OwnerCheckDecision:
    salt = require_salt_for_enforce(env)
    if stored.get("owner_fmt") == OWNER_FMT_V2 and stored.get("owner_hash_alg") != OWNER_HASH_ALG_V2:
        get_metrics().bump("owner_marker_lost_total")
        return OwnerCheckDecision(False, 403, "owner_marker_lost", reason="owner_marker_lost")
    if stored.get("owner_hash_alg") == OWNER_HASH_ALG_V2 and isinstance(stored.get("owner_hash_v2"), str):
        return _enforce_v2_record(turn_state, stored, caller_token, salt)
    if turn_state == "RUNNING_ATTACHED" or intent != "read_only":
        return _deny_for_state(turn_state, reason="unsalted_takeover_forbidden")
    if grace_enabled(FLAG_MUSE_OWNER_LEGACY_GRACE, env) and turn_state == "RUNNING_DETACHED":
        return _enforce_legacy_grace(stored, caller_token, salt)
    get_metrics().bump("owner_migration_unverifiable_total")
    return OwnerCheckDecision(False, 403, "owner_mismatch", reason="owner_migration_unverifiable")


def check(
    turn_state: str,
    stored: dict[str, Any],
    caller_token: str,
    *,
    intent: str = "attach",
    env: Mapping[str, str] | None = None,
) -> OwnerCheckDecision:
    eff_mode = resolved_mode(FLAG_MUSE_OWNER_POLICY_V2, env)
    if eff_mode == "off":
        return _legacy_decision(stored, caller_token)
    if eff_mode == "shadow":
        return _shadow_decision(stored, caller_token, env)
    return _enforce_decision(turn_state, stored, caller_token, intent, env)


def is_rb6_grace_ready(
    unsalted_accepts: int, enforce_turns: int, elapsed_s: float, turn_ttl_s: float
) -> bool:
    return (
        unsalted_accepts == 0
        and enforce_turns >= 1000
        and elapsed_s >= max(float(turn_ttl_s), 86400.0)
    )
