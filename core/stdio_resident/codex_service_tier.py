"""Env-configurable per-model serviceTier policy for Codex app-server v2 (0.173.0)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

SERVICE_TIER_ENABLED_ENV: Final[str] = "BRIDGE_CODEX_SERVICE_TIER_ENABLED"
MODEL_SERVICE_TIERS_ENV: Final[str] = "BRIDGE_CODEX_MODEL_SERVICE_TIERS"

_FALSY: Final[frozenset[str]] = frozenset({"0", "false", "no", "off", "disabled"})
_RESET_TIERS: Final[frozenset[str]] = frozenset({"default", "standard", "off", "none", "disabled"})
VALID_ACTIVE_SERVICE_TIERS: Final[frozenset[str]] = frozenset({"fast", "priority"})

# Bridge-local default for Business Fast promo (active until 2026-12-31, review reminder set).
# Applied strictly per-model to gpt-6.1-terra; gpt-6.1-sol stays on default until G-1 PoC.
DEFAULT_MODEL_SERVICE_TIERS: Final[Mapping[str, str]] = MappingProxyType({"gpt-6.1-terra": "fast"})


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def effective_env_for_service_tier(ctx_env: Mapping[str, str] | None) -> Mapping[str, str] | None:
    """Read daemon os.environ unless ctx_env explicitly sets a BRIDGE_CODEX_* tier key."""
    if not ctx_env:
        return None
    if SERVICE_TIER_ENABLED_ENV not in ctx_env and MODEL_SERVICE_TIERS_ENV not in ctx_env:
        return None
    merged = dict(os.environ)
    for key in (SERVICE_TIER_ENABLED_ENV, MODEL_SERVICE_TIERS_ENV):
        if key in ctx_env:
            merged[key] = str(ctx_env[key])
    return merged


def is_service_tier_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Global kill-switch for active Codex serviceTier (default ON; 0/false/no/off/disabled = OFF)."""
    raw = _env_source(env).get(SERVICE_TIER_ENABLED_ENV)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in _FALSY


def _normalize_tier(raw: object) -> tuple[str | None, bool]:
    """Return `(tier_or_none, recognized)`. Unrecognized values fail-closed to `(None, False)`."""
    if not isinstance(raw, str):
        return None, False
    cleaned = raw.strip().lower()
    if not cleaned:
        return None, False
    if cleaned in VALID_ACTIVE_SERVICE_TIERS:
        return cleaned, True
    if cleaned in _RESET_TIERS:
        return None, True
    return None, False


def validate_wire_service_tier(raw: object, *, allow_default: bool = False) -> str | None:
    """Fail-closed wire validator used at FSM boundary: allows only fast/priority (and default if requested)."""
    tier, recognized = _normalize_tier(raw)
    if not recognized:
        return None
    if tier is not None:
        return tier
    return "default" if allow_default else None


def parse_model_service_tiers(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Merge default per-model service tiers with optional `model=tier,...` env overrides."""
    tiers = dict(DEFAULT_MODEL_SERVICE_TIERS)
    raw = _env_source(env).get(MODEL_SERVICE_TIERS_ENV)
    if raw is None or not raw.strip():
        return tiers
    cleaned = raw.strip()
    if cleaned.lower() in _RESET_TIERS:
        return {}
    for entry in cleaned.split(","):
        part = entry.strip()
        if not part or "=" not in part:
            continue
        raw_model, raw_tier = part.split("=", 1)
        model = raw_model.strip().lower()
        if not model:
            continue
        tier, recognized = _normalize_tier(raw_tier)
        if not recognized:
            continue
        if tier is None:
            _ = tiers.pop(model, None)
        else:
            tiers[model] = tier
    return tiers


def resolve_codex_service_tier(
    model: object, *, explicit: object = None, env: Mapping[str, str] | None = None
) -> str | None:
    """Resolve active Codex `serviceTier` (`fast`/`priority`) or `None`. Global kill-switch wins first."""
    if not is_service_tier_enabled(env):
        return None
    explicit_tier, explicit_recognized = _normalize_tier(explicit)
    if explicit_recognized:
        return explicit_tier
    if not isinstance(model, str):
        return None
    norm_model = model.strip().lower()
    if not norm_model or norm_model == "default":
        return None
    return parse_model_service_tiers(env).get(norm_model)


def resolve_turn_wire_tier(
    raw_tier: object,
    current_tier: str | None,
    *,
    model: str | None,
    current_model: str | None,
    policy_resolved: bool = False,
) -> tuple[str | None, str | None]:
    """Return `(wire_tier, next_state_tier)` for `turn/start`, fail-closed and safe on warm-thread reset."""
    validated = validate_wire_service_tier(raw_tier, allow_default=True)
    active_prev = current_tier not in (None, "default")
    if validated == "default":
        return ("default", None) if active_prev else (None, None)
    if validated is not None:
        return validated, validated
    if policy_resolved or model != current_model:
        return ("default", None) if active_prev else (None, None)
    return current_tier, current_tier


def enrich_service_tier_params(
    params: Mapping[str, object],
    *,
    explicit: object = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Attach validated `service_tier` + `service_tier_resolved=True` so FSM resets warm threads when disabled."""
    out = dict(params)
    raw_explicit = explicit if explicit is not None else out.get("service_tier", out.get("serviceTier"))
    _ = out.pop("serviceTier", None)
    tier = resolve_codex_service_tier(out.get("model"), explicit=raw_explicit, env=env)
    out["service_tier_resolved"] = True
    if tier is not None:
        out["service_tier"] = tier
    else:
        _ = out.pop("service_tier", None)
    return out
