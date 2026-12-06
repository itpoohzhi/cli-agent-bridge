"""Env-configurable per-model serviceTier policy for Codex app-server v2 (0.173.0)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

SERVICE_TIER_ENABLED_ENV: Final[str] = "BRIDGE_CODEX_SERVICE_TIER_ENABLED"
MODEL_SERVICE_TIERS_ENV: Final[str] = "BRIDGE_CODEX_MODEL_SERVICE_TIERS"
FAST_ALL_ENV: Final[str] = "BRIDGE_CODEX_FAST_ALL_MODELS"
FAST_FLAG_PATH_ENV: Final[str] = "BRIDGE_CODEX_FAST_FLAG_PATH"
FAST_KILLSWITCH_PATH_ENV: Final[str] = "BRIDGE_CODEX_FAST_KILLSWITCH_PATH"
_SERVICE_TIER_ENV_KEYS: Final[tuple[str, ...]] = (
    SERVICE_TIER_ENABLED_ENV,
    MODEL_SERVICE_TIERS_ENV,
    FAST_ALL_ENV,
    FAST_FLAG_PATH_ENV,
    FAST_KILLSWITCH_PATH_ENV,
    "BRIDGE_STATE_DIR",
)

_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on", "enabled"})
_RESET_TIERS: Final[frozenset[str]] = frozenset({"default", "standard", "off", "none", "disabled"})
VALID_ACTIVE_SERVICE_TIERS: Final[frozenset[str]] = frozenset({"fast", "priority"})
# Business Fast promo default (active until 2026-12-31): gpt-6.1-terra=fast, gpt-6.1-sol=default.
DEFAULT_MODEL_SERVICE_TIERS: Final[Mapping[str, str]] = MappingProxyType({"gpt-6.1-terra": "fast"})


@dataclass(frozen=True, slots=True)
class LiveFastFlagState:
    """Typed live fast-flag state shared across policy (L0), store (L1), FSM (L0), and CLI (L2)."""

    fast_all: bool = False
    killswitch: bool = False


@dataclass(frozen=True, slots=True)
class CodexFastStatus:
    """Typed status snapshot returned by store and CLI operations."""

    fast_all: bool
    killswitch: bool
    service_tier_enabled: bool
    flag_path: str


@dataclass(frozen=True, slots=True)
class TurnWireTierRequest:
    """Typed request bundle for `resolve_turn_wire_tier_with_flag`."""

    model: str | None = None
    current_model: str | None = None
    policy_resolved: bool = False
    flag_state: LiveFastFlagState | None = None


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _norm_model(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _has_meaningful_raw(raw: object) -> bool:
    return raw is not None and (not isinstance(raw, str) or bool(raw.strip()))


def is_service_tier_enabled(
    env: Mapping[str, str] | None = None, *, flag_state: LiveFastFlagState | None = None
) -> bool:
    """Global kill-switch (env falsy > live flag killswitch > default ON)."""
    raw = _env_source(env).get(SERVICE_TIER_ENABLED_ENV)
    if raw is not None and raw.strip() and raw.strip().lower() not in _TRUTHY:
        return False
    if flag_state is not None and flag_state.killswitch:
        return False
    return True


def is_fast_all_enabled(
    env: Mapping[str, str] | None = None, *, flag_state: LiveFastFlagState | None = None
) -> bool:
    """Return True when `fast` tier is enabled for all Codex models via env or live flag state."""
    if not is_service_tier_enabled(env, flag_state=flag_state):
        return False
    raw = _env_source(env).get(FAST_ALL_ENV)
    if raw is not None and raw.strip():
        return raw.strip().lower() in _TRUTHY
    return flag_state.fast_all if flag_state is not None else False


def effective_env_for_service_tier(
    ctx_env: Mapping[str, str] | None, *, flag_state: LiveFastFlagState | None = None
) -> Mapping[str, str] | None:
    """Resolve effective 6-key tier env: daemon kill-switch in os.environ ALWAYS wins over ctx_env."""
    if not is_service_tier_enabled(os.environ, flag_state=flag_state):
        return {SERVICE_TIER_ENABLED_ENV: "0"}
    if not ctx_env or not any(key in ctx_env for key in _SERVICE_TIER_ENV_KEYS):
        return None
    out: dict[str, str] = {}
    for key in _SERVICE_TIER_ENV_KEYS:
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


def parse_model_service_tiers(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Merge default per-model tiers with `model=tier,...` overrides; invalid tier fails closed to default."""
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
    if not is_service_tier_enabled(env, flag_state=flag_state):
        return None
    if _has_meaningful_raw(explicit):
        explicit_tier, explicit_recognized = _normalize_tier(explicit)
        return explicit_tier if explicit_recognized else None
    norm_model = _norm_model(model)
    if not norm_model or norm_model == "default":
        return None
    if is_fast_all_enabled(env, flag_state=flag_state):
        return "fast"
    return parse_model_service_tiers(env).get(norm_model)


def resolve_turn_wire_tier(
    raw_tier: object,
    current_tier: str | None,
    *,
    model: str | None = None,
    current_model: str | None = None,
    policy_resolved: bool = False,
) -> tuple[str | None, str | None]:
    """Return `(wire_tier, next_state_tier)` for `turn/start`, enforcing daemon kill-switch and fail-closed reset."""
    active_prev = current_tier not in (None, "default")
    reset = ("default", None) if active_prev else (None, None)
    if not is_service_tier_enabled(os.environ):
        return reset
    tier, recognized = _normalize_tier(raw_tier)
    if recognized:
        return (tier, tier) if tier is not None else reset
    model_changed = _norm_model(model) != _norm_model(current_model)
    if _has_meaningful_raw(raw_tier) or policy_resolved or model_changed:
        return reset
    return current_tier, current_tier


def resolve_turn_wire_tier_with_flag(
    raw_tier: object, current_tier: str | None, req: TurnWireTierRequest
) -> tuple[str | None, str | None]:
    """Resolve `turn/start` wire tier with live `flag_state` kill-switch enforcement."""
    if req.flag_state is not None and req.flag_state.killswitch:
        active_prev = current_tier not in (None, "default")
        return ("default", None) if active_prev else (None, None)
    return resolve_turn_wire_tier(
        raw_tier,
        current_tier,
        model=req.model,
        current_model=req.current_model,
        policy_resolved=req.policy_resolved,
    )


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
