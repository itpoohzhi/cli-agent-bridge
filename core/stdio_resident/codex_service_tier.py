"""Env-configurable per-model serviceTier policy for Codex app-server v2 (0.173.0)."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Final

from core.state_paths import resolve_state_dir

SERVICE_TIER_ENABLED_ENV: Final[str] = "BRIDGE_CODEX_SERVICE_TIER_ENABLED"
MODEL_SERVICE_TIERS_ENV: Final[str] = "BRIDGE_CODEX_MODEL_SERVICE_TIERS"
FAST_ALL_ENV: Final[str] = "BRIDGE_CODEX_FAST_ALL_MODELS"
FAST_FLAG_PATH_ENV: Final[str] = "BRIDGE_CODEX_FAST_FLAG_PATH"
FAST_KILLSWITCH_PATH_ENV: Final[str] = "BRIDGE_CODEX_FAST_KILLSWITCH_PATH"

_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on", "enabled"})
_RESET_TIERS: Final[frozenset[str]] = frozenset({"default", "standard", "off", "none", "disabled"})
VALID_ACTIVE_SERVICE_TIERS: Final[frozenset[str]] = frozenset({"fast", "priority"})
_LIVE_FLAG_ENV_KEYS: Final[tuple[str, ...]] = (FAST_FLAG_PATH_ENV, "BRIDGE_STATE_DIR", FAST_KILLSWITCH_PATH_ENV)

# Bridge-local default for Business Fast promo (active until 2026-12-31, review reminder set).
# Applied strictly per-model to gpt-6.1-terra; gpt-6.1-sol stays on default until G-1 PoC.
DEFAULT_MODEL_SERVICE_TIERS: Final[Mapping[str, str]] = MappingProxyType({"gpt-6.1-terra": "fast"})

_FLAG_CACHE_LOCK = threading.Lock()
_FLAG_CACHE: dict[Path, tuple[tuple[int, int], dict[str, bool]]] = {}


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _norm_model(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _has_meaningful_raw(raw: object) -> bool:
    return raw is not None and (not isinstance(raw, str) or bool(raw.strip()))


def _should_read_live_flag(env: Mapping[str, str] | None) -> bool:
    return env is None or any(key in env for key in _LIVE_FLAG_ENV_KEYS)


def resolve_fast_flag_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve live fast-flag JSON path from `BRIDGE_CODEX_FAST_FLAG_PATH` or `resolve_state_dir(env)`."""
    raw = str(_env_source(env).get(FAST_FLAG_PATH_ENV) or "").strip()
    return Path(os.path.expanduser(raw)) if raw else resolve_state_dir(env) / "codex-fast-flag.json"


def _killswitch_file_active(env: Mapping[str, str] | None = None) -> bool:
    if not _should_read_live_flag(env):
        return False
    raw = str(_env_source(env).get(FAST_KILLSWITCH_PATH_ENV) or "").strip()
    try:
        return bool(raw) and Path(os.path.expanduser(raw)).exists()
    except OSError:
        return False


def read_live_fast_flag(env: Mapping[str, str] | None = None) -> dict[str, bool]:
    """Read live fast-flag JSON with thread-safe `(st_mtime_ns, st_size)` caching; fail safe to `{}`."""
    if not _should_read_live_flag(env):
        return {}
    flag_path = resolve_fast_flag_path(env)
    try:
        st = flag_path.stat()
    except OSError:
        with _FLAG_CACHE_LOCK:
            _FLAG_CACHE.pop(flag_path, None)
        return {}
    sig = (st.st_mtime_ns, st.st_size)
    with _FLAG_CACHE_LOCK:
        cached = _FLAG_CACHE.get(flag_path)
        if cached is not None and cached[0] == sig:
            return dict(cached[1])
    try:
        data = json.loads(flag_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    parsed = {k: bool(data[k]) for k in ("fast_all", "killswitch") if k in data and isinstance(data[k], bool)}
    with _FLAG_CACHE_LOCK:
        _FLAG_CACHE[flag_path] = (sig, parsed)
    return dict(parsed)


def is_service_tier_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Global kill-switch (env falsy > killswitch file / live flag killswitch > default ON)."""
    raw = _env_source(env).get(SERVICE_TIER_ENABLED_ENV)
    if raw is not None and raw.strip() and raw.strip().lower() not in _TRUTHY:
        return False
    return not (_killswitch_file_active(env) or read_live_fast_flag(env).get("killswitch") is True)


def is_fast_all_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when `fast` tier is enabled for all Codex models via env or live flag file."""
    if not is_service_tier_enabled(env):
        return False
    raw = _env_source(env).get(FAST_ALL_ENV)
    if raw is not None and raw.strip():
        return raw.strip().lower() in _TRUTHY
    return bool(read_live_fast_flag(env).get("fast_all", False))


def effective_env_for_service_tier(ctx_env: Mapping[str, str] | None) -> Mapping[str, str] | None:
    """Resolve effective 2-key tier env: daemon kill-switch in os.environ ALWAYS wins over ctx_env."""
    if not is_service_tier_enabled(os.environ):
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
    if not cleaned:
        return None, False
    if cleaned in VALID_ACTIVE_SERVICE_TIERS:
        return cleaned, True
    if cleaned in _RESET_TIERS:
        return None, True
    return None, False


def validate_wire_service_tier(raw: object, *, allow_default: bool = False) -> str | None:
    """Fail-closed wire validator at FSM boundary: enforces daemon kill-switch and allows only fast/priority."""
    if not is_service_tier_enabled(os.environ):
        return None
    tier, recognized = _normalize_tier(raw)
    if not recognized:
        return None
    if tier is not None:
        return tier
    return "default" if allow_default else None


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
        part = entry.strip()
        if "=" not in part:
            continue
        raw_model, raw_tier = part.split("=", 1)
        model = _norm_model(raw_model)
        if not model:
            continue
        tier, recognized = _normalize_tier(raw_tier)
        if not recognized or tier is None:
            tiers.pop(model, None)
        else:
            tiers[model] = tier
    return tiers


def resolve_codex_service_tier(
    model: object, *, explicit: object = None, env: Mapping[str, str] | None = None
) -> str | None:
    """Resolve active `serviceTier` (`fast`/`priority`) or `None`. Kill-switch and invalid explicit fail closed."""
    if not is_service_tier_enabled(env):
        return None
    if _has_meaningful_raw(explicit):
        explicit_tier, explicit_recognized = _normalize_tier(explicit)
        return explicit_tier if explicit_recognized else None
    norm_model = _norm_model(model)
    if not norm_model or norm_model == "default":
        return None
    if is_fast_all_enabled(env):
        return "fast"
    return parse_model_service_tiers(env).get(norm_model)


def resolve_turn_wire_tier(
    raw_tier: object,
    current_tier: str | None,
    *,
    model: str | None,
    current_model: str | None,
    policy_resolved: bool = False,
) -> tuple[str | None, str | None]:
    """Return `(wire_tier, next_state_tier)` for `turn/start`, enforcing daemon kill-switch and fail-closed reset."""
    active_prev = current_tier not in (None, "default")
    if not is_service_tier_enabled(os.environ):
        return ("default", None) if active_prev else (None, None)
    tier, recognized = _normalize_tier(raw_tier)
    if recognized:
        if tier is not None:
            return tier, tier
        return ("default", None) if active_prev else (None, None)
    model_changed = _norm_model(model) != _norm_model(current_model)
    if _has_meaningful_raw(raw_tier) or policy_resolved or model_changed:
        return ("default", None) if active_prev else (None, None)
    return current_tier, current_tier


def enrich_service_tier_params(
    params: Mapping[str, object],
    *,
    explicit: object = None,
    fallback_model: object = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Attach validated `service_tier` + `service_tier_resolved=True` using `params['model']` or `fallback_model`."""
    out = dict(params)
    param_tier = out.get("service_tier") if out.get("service_tier") is not None else out.get("serviceTier")
    raw_explicit = explicit if explicit is not None else param_tier
    out.pop("serviceTier", None)
    tier = resolve_codex_service_tier(out.get("model") or fallback_model, explicit=raw_explicit, env=env)
    out["service_tier_resolved"] = True
    if tier is not None:
        out["service_tier"] = tier
    else:
        out.pop("service_tier", None)
    return out
