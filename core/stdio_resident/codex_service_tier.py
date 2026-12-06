"""Env-configurable per-model serviceTier policy for Codex app-server v2 (0.173.0)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from core.stdio_resident.codex_fast_flag_store import (
    FAST_FLAG_PATH_ENV as FAST_FLAG_PATH_ENV,
    FAST_KILLSWITCH_PATH_ENV as FAST_KILLSWITCH_PATH_ENV,
    LiveFastFlagState as LiveFastFlagState,
    is_fast_killswitch_file_active,
    read_live_fast_flag,
)

SERVICE_TIER_ENABLED_ENV: Final[str] = "BRIDGE_CODEX_SERVICE_TIER_ENABLED"
MODEL_SERVICE_TIERS_ENV: Final[str] = "BRIDGE_CODEX_MODEL_SERVICE_TIERS"
FAST_ALL_ENV: Final[str] = "BRIDGE_CODEX_FAST_ALL_MODELS"

_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on", "enabled"})
_RESET_TIERS: Final[frozenset[str]] = frozenset({"default", "standard", "off", "none", "disabled"})
VALID_ACTIVE_SERVICE_TIERS: Final[frozenset[str]] = frozenset({"fast", "priority"})
# Business Fast promo default (active until 2026-12-31): gpt-6.1-terra=fast, gpt-6.1-sol=default.
DEFAULT_MODEL_SERVICE_TIERS: Final[Mapping[str, str]] = MappingProxyType({"gpt-6.1-terra": "fast"})


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _norm_model(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _has_meaningful_raw(raw: object) -> bool:
    return raw is not None and (not isinstance(raw, str) or bool(raw.strip()))


def _resolve_flag_state(
    flag_state: LiveFastFlagState | None, env: Mapping[str, str] | None
) -> LiveFastFlagState:
    return flag_state if flag_state is not None else read_live_fast_flag(env)


def is_service_tier_enabled(
    env: Mapping[str, str] | None = None, *, flag_state: LiveFastFlagState | None = None
) -> bool:
    """Global kill-switch (env falsy > killswitch file / live flag killswitch > default ON)."""
    raw = _env_source(env).get(SERVICE_TIER_ENABLED_ENV)
    if raw is not None and raw.strip() and raw.strip().lower() not in _TRUTHY:
        return False
    if is_fast_killswitch_file_active(env):
        return False
    return not _resolve_flag_state(flag_state, env).killswitch


def is_fast_all_enabled(
    env: Mapping[str, str] | None = None, *, flag_state: LiveFastFlagState | None = None
) -> bool:
    """Return True when `fast` tier is enabled for all Codex models via env or live flag file."""
    state = _resolve_flag_state(flag_state, env)
    if not is_service_tier_enabled(env, flag_state=state):
        return False
    raw = _env_source(env).get(FAST_ALL_ENV)
    if raw is not None and raw.strip():
        return raw.strip().lower() in _TRUTHY
    return state.fast_all


def effective_env_for_service_tier(
    ctx_env: Mapping[str, str] | None, *, flag_state: LiveFastFlagState | None = None
) -> Mapping[str, str] | None:
    """Resolve effective 2-key tier env: daemon kill-switch in os.environ ALWAYS wins over ctx_env."""
    if not is_service_tier_enabled(os.environ, flag_state=flag_state):
        return {SERVICE_TIER_ENABLED_ENV: "0"}
    if not ctx_env or (SERVICE_TIER_ENABLED_ENV not in ctx_env and MODEL_SERVICE_TIERS_ENV not in ctx_env):
        return None
    out: dict[str, str] = {}
    for key in (SERVICE_TIER_ENABLED_ENV, MODEL_SERVICE_TIERS_ENV):
        if key in ctx_env:
            out[key] = str(ctx_env[key])
        elif key in os.environ:
            out[key] = os.environ[key]
    return out


def _normalize_tier(raw: object) -> tuple[str | None, bool]:
    """Return `(tier_or_none, recognized)`. Unrecognized strings return `(None, False)`."""
    if not isinstance(raw, str):
        return None, False
    cleaned = raw.strip().lower()
    if cleaned in VALID_ACTIVE_SERVICE_TIERS:
        return cleaned, True
    if cleaned in _RESET_TIERS:
        return None, True
    return None, False


def validate_wire_service_tier(
    raw: object, *, allow_default: bool = False, flag_state: LiveFastFlagState | None = None
) -> str | None:
    """Fail-closed wire validator at FSM boundary: enforces daemon kill-switch and allows only fast/priority."""
    if not is_service_tier_enabled(os.environ, flag_state=flag_state):
        return None
    tier, recognized = _normalize_tier(raw)
    if not recognized:
        return None
    return tier if tier is not None else ("default" if allow_default else None)


def parse_model_service_tiers(
    env: Mapping[str, str] | None = None, *, flag_state: LiveFastFlagState | None = None
) -> dict[str, str]:
    """Merge default per-model tiers with `model=tier,...` overrides; invalid tier fails closed to default."""
    _ = flag_state
    tiers = dict(DEFAULT_MODEL_SERVICE_TIERS)
    raw = _env_source(env).get(MODEL_SERVICE_TIERS_ENV)
    if raw is None or not raw.strip():
        return tiers
    cleaned = raw.strip()
    if cleaned.lower() in _RESET_TIERS:
        return {}
    for entry in cleaned.split(","):
        if "=" not in entry:
            continue
        raw_model, raw_tier = entry.split("=", 1)
        model = _norm_model(raw_model)
        if not model:
            continue
        tier, recognized = _normalize_tier(raw_tier)
        if not recognized or tier is None:
            _ = tiers.pop(model, None)
        else:
            tiers[model] = tier
    return tiers


def resolve_codex_service_tier(
    model: object,
    *,
    explicit: object = None,
    env: Mapping[str, str] | None = None,
    flag_state: LiveFastFlagState | None = None,
) -> str | None:
    """Resolve active `serviceTier` (`fast`/`priority`) or `None`. Kill-switch and invalid explicit fail closed."""
    state = _resolve_flag_state(flag_state, env)
    if not is_service_tier_enabled(env, flag_state=state):
        return None
    if _has_meaningful_raw(explicit):
        explicit_tier, explicit_recognized = _normalize_tier(explicit)
        return explicit_tier if explicit_recognized else None
    norm_model = _norm_model(model)
    if not norm_model or norm_model == "default":
        return None
    if is_fast_all_enabled(env, flag_state=state):
        return "fast"
    return parse_model_service_tiers(env, flag_state=state).get(norm_model)


def resolve_turn_wire_tier(
    raw_tier: object,
    current_tier: str | None,
    *,
    model: str | None,
    current_model: str | None,
    policy_resolved: bool = False,
    flag_state: LiveFastFlagState | None = None,
) -> tuple[str | None, str | None]:
    """Return `(wire_tier, next_state_tier)` for `turn/start`, enforcing daemon kill-switch and fail-closed reset."""
    active_prev = current_tier not in (None, "default")
    reset = ("default", None) if active_prev else (None, None)
    if not is_service_tier_enabled(os.environ, flag_state=flag_state):
        return reset
    tier, recognized = _normalize_tier(raw_tier)
    if recognized:
        return (tier, tier) if tier is not None else reset
    model_changed = _norm_model(model) != _norm_model(current_model)
    if _has_meaningful_raw(raw_tier) or policy_resolved or model_changed:
        return reset
    return current_tier, current_tier


def enrich_service_tier_params(
    params: Mapping[str, object],
    *,
    explicit: object = None,
    fallback_model: object = None,
    env: Mapping[str, str] | None = None,
    flag_state: LiveFastFlagState | None = None,
) -> dict[str, object]:
    """Attach validated `service_tier` + `service_tier_resolved=True` using `params['model']` or `fallback_model`."""
    out = dict(params)
    param_tier = out.get("service_tier") if out.get("service_tier") is not None else out.get("serviceTier")
    raw_explicit = explicit if explicit is not None else param_tier
    _ = out.pop("serviceTier", None)
    tier = resolve_codex_service_tier(
        out.get("model") or fallback_model, explicit=raw_explicit, env=env, flag_state=flag_state
    )
    out["service_tier_resolved"] = True
    if tier is not None:
        out["service_tier"] = tier
    else:
        _ = out.pop("service_tier", None)
    return out
