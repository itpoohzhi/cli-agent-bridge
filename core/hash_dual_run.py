"""Dual-run and dual-digest transition helpers for `canon-bridge/v1`.

Modeled on `CommittedSessionState` dual-digest verification
(`core/resident_history.py:270-272`):
- Default (`dual_run=False, enforce=False`): legacy digest only, zero overhead.
- Dual-run (`BRIDGE_CANON_HASH_DUAL_RUN=1`, `enforce=False`): computes both
  legacy and canonical digests, keeps legacy active for 0% invalidation (`A9`),
  and invokes optional `on_mismatch` telemetry callbacks.
- Enforce (`BRIDGE_CANON_HASH_ENFORCE=1`): switches active digest and matching
  to `canon-bridge/v1` with instant rollback by clearing the enforce flag.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict, Unpack

from core.canonical_hash import CANON_VERSION, domain_hash
from core.runtime_env import DynamicFlagSource

FLAG_CANON_HASH_DUAL_RUN = "BRIDGE_CANON_HASH_DUAL_RUN"
FLAG_CANON_HASH_ENFORCE = "BRIDGE_CANON_HASH_ENFORCE"

_DUAL_RUN_SOURCE = DynamicFlagSource(FLAG_CANON_HASH_DUAL_RUN, default=False)
_ENFORCE_SOURCE = DynamicFlagSource(FLAG_CANON_HASH_ENFORCE, default=False)
_VALID_OPTION_KEYS = frozenset({"dual_run", "enforce", "on_mismatch", "version"})


def is_canon_hash_dual_run_enabled() -> bool:
    """Return dynamic flag `BRIDGE_CANON_HASH_DUAL_RUN` (default False)."""
    return _DUAL_RUN_SOURCE.enabled(fallback=False)


def is_canon_hash_enforce_enabled() -> bool:
    """Return dynamic flag `BRIDGE_CANON_HASH_ENFORCE` (default False)."""
    return _ENFORCE_SOURCE.enabled(fallback=False)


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


def _resolve_flags(
    dual_opt: bool | None, enforce_opt: bool | None
) -> tuple[bool, bool]:
    use_enforce = (
        is_canon_hash_enforce_enabled() if enforce_opt is None else bool(enforce_opt)
    )
    use_dual = is_canon_hash_dual_run_enabled() if dual_opt is None else bool(dual_opt)
    return use_dual, use_enforce


def _compute_pair(
    domain: str,
    value: Any,
    legacy_fn: Callable[[], str],
    flags: tuple[bool, bool, str],
) -> tuple[str, str]:
    use_dual, use_enforce, version = flags
    legacy_digest = legacy_fn() if (use_dual or not use_enforce) else ""
    canon_digest = (
        domain_hash(domain, value, version=version) if (use_dual or use_enforce) else ""
    )
    return legacy_digest, canon_digest


def compute_dual_digest(
    domain: str,
    value: Any,
    legacy_fn: Callable[[], str],
    **options: Unpack[DualDigestOptions],
) -> DualDigestResult:
    """Compute legacy and/or `canon-bridge/v1` digests with transition flags.

    Supports keyword arguments `dual_run`, `enforce`, `on_mismatch`, `version`.
    """
    unknown = set(options) - _VALID_OPTION_KEYS
    if unknown:
        raise TypeError(f"unexpected keyword argument(s): {', '.join(sorted(unknown))}")
    use_dual, use_enforce = _resolve_flags(
        options.get("dual_run"), options.get("enforce")
    )
    version = options.get("version") or CANON_VERSION
    legacy_digest, canon_digest = _compute_pair(
        domain, value, legacy_fn, (use_dual, use_enforce, version)
    )
    mismatch = (
        bool(legacy_digest) and bool(canon_digest) and legacy_digest != canon_digest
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
    on_mismatch = options.get("on_mismatch")
    if mismatch and on_mismatch is not None:
        on_mismatch(result)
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

    - In `enforce=True` mode: requires non-empty canonical digests to match.
    - In `enforce=False` mode (legacy, dual-run, or rollback): prefers canonical
      comparison when both canonical digests exist, and falls back to legacy
      comparison whenever either side lacks a canonical digest (`A9`).
    """
    use_enforce = is_canon_hash_enforce_enabled() if enforce is None else bool(enforce)
    if use_enforce:
        return bool(stored_canon and current_canon) and hmac.compare_digest(
            stored_canon, current_canon
        )
    if stored_canon and current_canon:
        return hmac.compare_digest(stored_canon, current_canon)
    return bool(stored_legacy and current_legacy) and hmac.compare_digest(
        stored_legacy, current_legacy
    )
