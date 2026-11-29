"""Dual-run and dual-digest transition helpers for `canon-bridge/v1`.

Modeled on `CommittedSessionState` dual-digest verification
(`core/resident_history.py`):
- Default (`dual_run=False, enforce=False`): legacy digest only, zero overhead.
- Dual-run (`BRIDGE_CANON_HASH_DUAL_RUN=1`, `enforce=False`): computes both
  legacy and shadow canonical digests, keeps legacy authoritative for 0%
  invalidation (`A9`), and fires `on_mismatch` only on real canonicalization
  drift (isolated via `try/except`).
- Enforce (`BRIDGE_CANON_HASH_ENFORCE=1`): switches active digest to
  `canon-bridge/v1` while still computing/preserving `legacy_digest` so instant
  rollback (`ENFORCE=1 -> 0`) never invalidates sessions or keys.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict, Unpack

from core.canonical_hash import CANON_VERSION, canonical_bytes, domain_hash
from core.runtime_env import DynamicFlagSource

FLAG_CANON_HASH_DUAL_RUN = "BRIDGE_CANON_HASH_DUAL_RUN"
FLAG_CANON_HASH_ENFORCE = "BRIDGE_CANON_HASH_ENFORCE"

_DUAL_RUN_SOURCE = DynamicFlagSource(FLAG_CANON_HASH_DUAL_RUN, default=False)
_ENFORCE_SOURCE = DynamicFlagSource(FLAG_CANON_HASH_ENFORCE, default=False)
_VALID_OPTION_KEYS = frozenset(
    {"dual_run", "enforce", "on_mismatch", "version", "legacy_equiv_fn"}
)
_mismatch_hook_errors = 0


def is_canon_hash_dual_run_enabled() -> bool:
    """Return dynamic flag `BRIDGE_CANON_HASH_DUAL_RUN` (default False)."""
    return _DUAL_RUN_SOURCE.enabled(fallback=False)


def is_canon_hash_enforce_enabled() -> bool:
    """Return dynamic flag `BRIDGE_CANON_HASH_ENFORCE` (default False)."""
    return _ENFORCE_SOURCE.enabled(fallback=False)


def mismatch_hook_error_count() -> int:
    """Return cumulative count of exceptions swallowed from `on_mismatch` hooks."""
    return _mismatch_hook_errors


def safe_compare_digest(left: str, right: str) -> bool:
    """Constant-time string comparison safe on non-ASCII and surrogate inputs."""
    if not isinstance(left, str) or not isinstance(right, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        return False
    return hmac.compare_digest(
        left.encode("utf-8", "surrogatepass"),
        right.encode("utf-8", "surrogatepass"),
    )


_safe_compare_digest = safe_compare_digest


@dataclass(frozen=True, slots=True)
class DualDigestResult:
    """Result of computing legacy and/or canonical digests for a domain."""

    domain: str
    legacy_digest: str
    canon_digest: str
    active_digest: str
    canon_version: str
    dual_run: bool
    enforce: bool
    mismatch: bool


class DualDigestOptions(TypedDict, total=False):
    """Keyword options for `compute_dual_digest`."""

    dual_run: bool | None
    enforce: bool | None
    on_mismatch: Callable[[DualDigestResult], None] | None
    version: str
    legacy_equiv_fn: Callable[[], str] | None


def _resolve_flags(
    dual_opt: bool | None, enforce_opt: bool | None
) -> tuple[bool, bool]:
    use_enforce = (
        is_canon_hash_enforce_enabled() if enforce_opt is None else bool(enforce_opt)
    )
    use_dual = is_canon_hash_dual_run_enabled() if dual_opt is None else bool(dual_opt)
    return use_dual, use_enforce


def _validate_label_or_raise(label: str, field_name: str) -> None:
    if not isinstance(label, str) or not label or "\x00" in label:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ValueError(f"{field_name} must be a non-empty string without NUL bytes")


def _compute_canon(
    domain: str, value: Any, version: str, use_enforce: bool
) -> tuple[str, bool]:
    _validate_label_or_raise(version, "version")
    _validate_label_or_raise(domain, "domain")
    if use_enforce:
        return domain_hash(domain, value, version=version), False
    try:
        return domain_hash(domain, value, version=version), False
    except (ValueError, TypeError, RecursionError):
        return "", True


def _compute_drift(
    value: Any,
    legacy_digest: str,
    canon_failed: bool,
    legacy_equiv_fn: Callable[[], str] | None,
) -> bool:
    if canon_failed:
        return True
    if not legacy_digest:
        return False
    try:
        equiv = (
            legacy_equiv_fn()
            if legacy_equiv_fn is not None
            else hashlib.sha256(canonical_bytes(value)).hexdigest()
        )
    except (ValueError, TypeError, RecursionError):
        return True
    return not safe_compare_digest(legacy_digest, equiv)


def _notify_mismatch(
    callback: Callable[[DualDigestResult], None] | None,
    result: DualDigestResult,
) -> None:
    global _mismatch_hook_errors
    if not result.mismatch or callback is None:
        return
    try:
        callback(result)
    except Exception:
        _mismatch_hook_errors += 1


def compute_dual_digest(
    domain: str,
    value: Any,
    legacy_fn: Callable[[], str],
    **options: Unpack[DualDigestOptions],
) -> DualDigestResult:
    """Compute legacy and/or `canon-bridge/v1` digests with transition flags.

    Supports keyword arguments `dual_run`, `enforce`, `on_mismatch`, `version`,
    and `legacy_equiv_fn`. Always computes `legacy_digest` so rollback from
    `enforce=True` to `enforce=False` never invalidates stored state.
    """
    unknown = set(options) - _VALID_OPTION_KEYS
    if unknown:
        raise TypeError(f"unexpected keyword argument(s): {', '.join(sorted(unknown))}")
    use_dual, use_enforce = _resolve_flags(
        options.get("dual_run"), options.get("enforce")
    )
    version = options.get("version") or CANON_VERSION
    legacy_digest = legacy_fn()
    canon_digest, mismatch = "", False
    if use_dual or use_enforce:
        canon_digest, canon_failed = _compute_canon(domain, value, version, use_enforce)
        mismatch = _compute_drift(
            value, legacy_digest, canon_failed, options.get("legacy_equiv_fn")
        )
    result = DualDigestResult(
        domain=domain,
        legacy_digest=legacy_digest,
        canon_digest=canon_digest,
        active_digest=canon_digest if use_enforce else legacy_digest,
        canon_version=version if canon_digest else "",
        dual_run=use_dual,
        enforce=use_enforce,
        mismatch=mismatch,
    )
    _notify_mismatch(options.get("on_mismatch"), result)
    return result


def matches_dual_digest(
    stored_legacy: str,
    stored_canon: str,
    current_legacy: str,
    current_canon: str,
    *,
    enforce: bool | None = None,
) -> bool:
    """Compare stored and current dual digests with zero-invalidation fallback.

    - In `enforce=False` mode (legacy, shadow dual-run, or rollback): legacy is
      ALWAYS authoritative; canonical digest is shadow-only.
    - In `enforce=True` mode: requires canonical digests to match whenever
      `stored_canon` is present, with clean dual-read fallback to legacy for
      pre-migration legacy-only records (`stored_canon == ""`).
    """
    use_enforce = is_canon_hash_enforce_enabled() if enforce is None else bool(enforce)
    if not use_enforce:
        return bool(stored_legacy and current_legacy) and safe_compare_digest(
            stored_legacy, current_legacy
        )
    if stored_canon:
        return bool(current_canon) and safe_compare_digest(stored_canon, current_canon)
    return bool(stored_legacy and current_legacy) and safe_compare_digest(
        stored_legacy, current_legacy
    )
