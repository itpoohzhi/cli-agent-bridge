"""Provider capacity ceilings and resident pool slot alignment.

``StdioProcessPool`` slot accounting is additive (verified in
``core/stdio_resident/process_pool.py:430-450``): hot/regular slots are checked
against ``max_slots`` while ephemeral slots are checked *separately* against
``max_ephemeral_slots``. Therefore the maximum number of live handles is
``total_handles = max_slots + max_ephemeral_slots``.

Consequences for alignment:

* ``qoder-acp`` has a hard provider ceiling of 20 concurrent processes. We map it
  to ``max_slots=19`` and ``max_ephemeral_slots=1`` so that ``19 + 1 = 20`` never
  exceeds the ceiling (see ``align_pool_config``).
* ``codex-app-server-v2`` keeps its legacy ``target`` clamp (see
  ``align_codex_v2_pool_slots``) for backwards compatibility; it is intentionally
  not re-derived from the additive model.
"""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.session_plane.capabilities import DEFAULT_CAPABILITIES
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.provider_capacity import ProviderCapacityPool
from core.zero_canon_fs import read_gigarc_bool, resolve_hub_dynamic_config

PROVIDER_ACTIVE_CAPS: dict[str, int] = {"qoder-acp": 20}
PROVIDER_EPHEMERAL_CAPS: dict[str, int] = {"qoder-acp": 1}

CODEX_POOL_UNIFIED_CAP_FLAG = "BRIDGE_CODEX_POOL_UNIFIED_CAP_ENABLED"
PROVIDER_CEILING_CLAMP_FLAG = "BRIDGE_PROVIDER_CEILING_CLAMP_ENABLED"
_ENV_CODEX_POOL_TOTAL_CAP = "BRIDGE_CODEX_POOL_TOTAL_CAP"
_DEFAULT_CODEX_POOL_TOTAL_CAP = 20


def _is_codex_pool_unified_cap_enabled(env: Mapping[str, str]) -> bool:
    return read_gigarc_bool(
        CODEX_POOL_UNIFIED_CAP_FLAG,
        resolve_hub_dynamic_config(env),
        environ=env,
        default=False,
    )


def _provider_max_concurrent(driver_config: Mapping[str, Any], *, flat: bool) -> int | None:
    """`limits.max_concurrent`; при `flat=True` — также плоское `max_concurrent` fleet.json."""
    limits = driver_config.get("limits")
    raw = limits.get("max_concurrent") if isinstance(limits, Mapping) else None
    if raw is None and flat:
        raw = driver_config.get("max_concurrent")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 2:
        return None
    return raw


def _total_cap(env: Mapping[str, str]) -> int:
    raw = (env.get(_ENV_CODEX_POOL_TOTAL_CAP) or "").strip()
    return max(2, min(int(raw), 64)) if raw.isascii() and raw.isdigit() else _DEFAULT_CODEX_POOL_TOTAL_CAP


def _codex_pool_target(env: Mapping[str, str], driver_config: Mapping[str, Any]) -> int | None:
    unified = _is_codex_pool_unified_cap_enabled(env)
    raw_mc = _provider_max_concurrent(driver_config, flat=unified)
    if raw_mc is None:
        return None
    target = max(2, min(raw_mc, 64))
    return min(target, _total_cap(env)) if unified else target


def _env_unset(env: Mapping[str, str], name: str) -> bool:
    return not (env.get(name) or "").strip()


def align_codex_v2_pool_slots(
    pool_cfg: StdioPoolConfig,
    env: Mapping[str, str],
    driver_config: Mapping[str, Any] | None,
) -> StdioPoolConfig:
    """Align Codex v2 ephemeral/hot slot caps with provider max_concurrent unless env overrides.

    Legacy semantics are retained for backwards compatibility: ``max_slots`` is raised to
    ``target`` and ``max_ephemeral_slots`` is clamped to ``min(target, max_slots)``. Because the
    pool is additive (``max_slots + max_ephemeral_slots`` handles), this does NOT cap total
    handles at ``target``; Codex deployments rely on that existing behaviour, so it is kept as is.

    Плоское поле `max_concurrent` (реальный fleet.json) читается только при
    `BRIDGE_CODEX_POOL_UNIFIED_CAP_ENABLED`; иначе поведение прежнее (`limits.max_concurrent`).
    """
    target = _codex_pool_target(env, driver_config) if isinstance(driver_config, Mapping) else None
    if target is None:
        return pool_cfg
    updates: dict[str, Any] = {}
    if _env_unset(env, "BRIDGE_STDIO_MAX_SLOTS"):
        new_max = max(pool_cfg.max_slots, target)
        updates["max_slots"] = new_max
        if _env_unset(env, "BRIDGE_STDIO_MAX_SLOTS_PER_PRINCIPAL"):
            updates["max_slots_per_principal"] = new_max
    if _env_unset(env, "BRIDGE_STDIO_MAX_EPHEMERAL_SLOTS"):
        updates["max_ephemeral_slots"] = min(target, updates.get("max_slots", pool_cfg.max_slots))
    return dataclasses.replace(pool_cfg, **updates) if updates else pool_cfg


def _dynamic_ceiling_override(
    provider_id: str, env: Mapping[str, str] | None,
) -> int | None:
    """Read a positive provider or backend ceiling from dynamic configuration."""
    try:
        config_path: Path = resolve_hub_dynamic_config(env)
        document: Any = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    ceilings: Any = document.get("provider_ceilings")
    if not isinstance(ceilings, dict):
        return None
    candidates: list[str] = [provider_id]
    for proto, cap in DEFAULT_CAPABILITIES.items():
        if provider_id == proto or provider_id in cap.backend_ids:
            candidates.extend(cap.backend_ids)
    for candidate in candidates:
        raw: Any = ceilings.get(candidate)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    return None


def _provider_ceiling(
    provider_id: str, env: Mapping[str, str] | None = None,
) -> int | None:
    """Resolve dynamic, legacy, then declared resident capacity."""
    override = _dynamic_ceiling_override(provider_id, env)
    if override is not None:
        return override
    legacy = PROVIDER_ACTIVE_CAPS.get(provider_id)
    if legacy is not None:
        return legacy
    for proto, cap in DEFAULT_CAPABILITIES.items():
        if cap.transport_class == "stdio_resident" and (
            provider_id == proto or provider_id in cap.backend_ids
        ):
            return cap.max_slots
    return None


def effective_active_cap(
    provider_id: str,
    driver_config: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> int | None:
    """Apply a positive provider configuration limit below the hard ceiling."""
    ceil_val = _provider_ceiling(provider_id, env)
    if ceil_val is None:
        return None
    config = driver_config if driver_config is not None else {}
    limits = config.get("limits")
    raw = limits.get("max_concurrent") if isinstance(limits, Mapping) else None
    if raw is None:
        raw = config.get("max_concurrent")
    yaml_cap = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None
    return min(ceil_val, yaml_cap) if yaml_cap is not None else ceil_val


def _is_provider_ceiling_clamp_enabled(env: Mapping[str, str]) -> bool:
    return read_gigarc_bool(
        PROVIDER_CEILING_CLAMP_FLAG,
        resolve_hub_dynamic_config(env),
        environ=env,
        default=False,
    )


def align_pool_config(
    protocol: str,
    pool_cfg: StdioPoolConfig,
    env: Mapping[str, str],
    driver_config: Mapping[str, Any] | None = None,
) -> StdioPoolConfig:
    """Split provider capacity between regular and ephemeral handles.

    Legacy providers remain enabled unconditionally. Other resident providers
    require the ceiling clamp flag. Explicit lower slot overrides are preserved.
    Codex v2 retains its dedicated alignment behavior.
    """
    if protocol in ("codex-app-server-v2", "codex_app_server_v2"):
        return align_codex_v2_pool_slots(pool_cfg, env, driver_config)
    if protocol not in PROVIDER_ACTIVE_CAPS and not _is_provider_ceiling_clamp_enabled(env):
        return pool_cfg
    target = effective_active_cap(protocol, driver_config, env)
    if target is None:
        return pool_cfg
    eph_cap = min(PROVIDER_EPHEMERAL_CAPS.get(protocol, 1), max(0, target - 1))
    reg_cap = max(1, target - eph_cap)
    updates: dict[str, int] = {}
    for field, value, name in (
        ("max_slots", reg_cap, "BRIDGE_STDIO_MAX_SLOTS"),
        ("max_slots_per_principal", reg_cap, "BRIDGE_STDIO_MAX_SLOTS_PER_PRINCIPAL"),
        ("max_ephemeral_slots", eph_cap, "BRIDGE_STDIO_MAX_EPHEMERAL_SLOTS"),
    ):
        if _env_unset(env, name):
            updates[field] = value
            continue
        current: int = getattr(pool_cfg, field)
        if current > value:
            updates[field] = value
    return dataclasses.replace(pool_cfg, **updates) if updates else pool_cfg


def align_pool_slots(pool: ProviderCapacityPool) -> dict[str, int]:
    """Return the provider pool's current free-slot mapping."""
    return pool.snapshot_free_slots()


def alignment_violations(
    pool: ProviderCapacityPool, mapping: Mapping[str, int],
) -> list[str]:
    """Report missing, extra, or differing entries against the current snapshot."""
    snapshot = pool.snapshot_free_slots()
    return [
        f"{provider_id}: expected {snapshot.get(provider_id)}, got {mapping.get(provider_id)}"
        for provider_id in sorted(snapshot.keys() | mapping.keys())
        if snapshot.get(provider_id) != mapping.get(provider_id)
    ]


def claim_aligned_slot(pool: ProviderCapacityPool, provider_id: str) -> bool:
    return pool.claim(provider_id)
