"""Validate logical effort separately from CLI effort capability."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path

from core.effort_outcome import EffortOutcome, build_effort_outcome, log_suffix, wire_headers
from core.effort_policy import EFFORT_LEVELS
from core.effortless_policy import resolve_request_effort


class EffortRequestError(ValueError):
    """Invalid effort supplied by a client."""

    status_code = 400

    def __init__(self, value: object, allowed: tuple[str, ...], *, code: str = "unsupported_reasoning_effort") -> None:
        self.detail: dict[str, object] = {
            "type": code,
            "message": (f"Model {value!r} is not in the active catalog" if code == "model_not_in_catalog"
                        else f"Unsupported reasoning_effort {value!r}; allowed: {allowed}"),
        }
        super().__init__(str(self.detail))


def declared_support(item: Mapping[str, object] | None) -> bool:
    return item is not None and item.get("effort_supported", True) is not False


def validate_pre_dispatch_capability(
    model_id: str, requested_effort: object, catalog_item: Mapping[str, object] | None,
    *, require_known_model: bool = True,
) -> EffortOutcome:
    """Чистый preflight: модель не подменяется; неизвестная модель/уровень дают отказ.

    Явное отключение проверки модели разрешает только отсутствие CLI effort.
    Физически неподдерживаемый флаг снимается по RATCHET-EFFORT-001.
    """
    if catalog_item is None:
        if require_known_model:
            raise EffortRequestError(model_id, (), code="model_not_in_catalog")
        catalog_item = {"efforts": ("off",), "default_effort": "off", "effort_supported": False}
    use_default = requested_effort is None or (isinstance(requested_effort, str) and not requested_effort.strip())
    candidate = catalog_item.get("default_effort") if use_default else requested_effort
    dec = resolve_request_effort(candidate, catalog_item, EFFORT_LEVELS, clamp_enabled=False)
    allowed = catalog_item.get("efforts", ())
    if dec.error or not dec.effort or not dec.effort.strip():
        raise EffortRequestError(requested_effort, tuple(v for v in allowed if isinstance(v, str)) if isinstance(allowed, (tuple, list)) else ())
    return build_effort_outcome(
        requested_effort if isinstance(requested_effort, str) else "",
        logical=dec.effort, source="default" if use_default else dec.source or "request",
        cli_supported=declared_support(catalog_item),
    )


def cli_effort(item: Mapping[str, object] | None, logical_effort: str) -> str:
    return logical_effort if declared_support(item) else "off"


def effort_cli_args(effort: str) -> list[str]:
    return [] if not effort.strip() or effort.strip() == "off" else ["--effort", effort.strip()]


def resolve_request(raw_effort: object, model_item: Mapping[str, object]) -> EffortOutcome:
    dec = resolve_request_effort(raw_effort, model_item, EFFORT_LEVELS)
    if dec.error:
        raise EffortRequestError(raw_effort, tuple(model_item.get("efforts", ())))
    return build_effort_outcome(
        raw_effort, logical=dec.effort, source=dec.source,
        cli_supported=declared_support(model_item),
    )


def _dynamic_default(path: object, model_id: str) -> object:
    if path is None:
        return None
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(config, dict):
        return None
    defaults = config.get("default_efforts", {})
    if isinstance(defaults, dict) and model_id in defaults:
        return defaults[model_id]
    return config.get("default_effort")


def apply_request_effort(
    req: object, model_id: str, model_item: Mapping[str, object],
    dynamic_config_path: object = None,
) -> tuple[str | None, str, dict[str, object] | None]:
    raw = req.get("reasoning_effort") if isinstance(req, Mapping) else getattr(
        req, "reasoning_effort", None
    )
    item = dict(model_item)
    default = _dynamic_default(dynamic_config_path, model_id)
    if raw is None and default is not None:
        item["default_effort"] = default
    try:
        outcome = resolve_request(raw, item)
    except EffortRequestError as exc:
        return None, "request" if raw is not None else "default", exc.detail
    return outcome.logical, outcome.source, None


def ingress_telemetry(
    raw_effort: object, model_item: Mapping[str, object], effort: str, source: str,
) -> EffortOutcome:
    return build_effort_outcome(
        raw_effort, logical=effort, source=source,
        cli_supported=declared_support(model_item),
    )


def _outcome(ctx: object) -> EffortOutcome:
    if isinstance(ctx, EffortOutcome):
        return ctx
    value = (
        ctx.get("effort_telemetry") or ctx.get("outcome")
        if isinstance(ctx, Mapping) else getattr(ctx, "outcome", None)
    )
    if not isinstance(value, EffortOutcome):
        raise TypeError("Expected EffortOutcome or context containing outcome")
    return value


def _mapping_fields(ctx: object) -> dict[str, str] | None:
    value = ctx.get("effort_telemetry") if isinstance(ctx, Mapping) else None
    if not isinstance(value, Mapping):
        return None
    return {
        "effort_requested": str(value.get("effort_requested", "")),
        "effort_effective": str(value.get("effort_effective", "")),
        "effort_stripped": "1" if value.get("effort_stripped") else "0",
        "effort_degraded": "1" if value.get("effort_degraded") else "0",
    }


def log_fields(ctx: object) -> str:
    fields = _mapping_fields(ctx)
    if fields is not None:
        return " ".join(f"{key}={value}" for key, value in fields.items())
    if isinstance(ctx, Mapping) and not (ctx.get("effort_telemetry") or ctx.get("outcome")):
        return ""
    return log_suffix(_outcome(ctx))


def _enabled(value: object) -> bool:
    return value is True or (
        isinstance(value, str) and value.lower() in ("1", "true", "yes", "on")
    )


def _headers_enabled(ctx_or_outcome: object) -> bool:
    configured = ctx_or_outcome.get("expose_effort_headers", True) if isinstance(ctx_or_outcome, Mapping) else getattr(ctx_or_outcome, "expose_effort_headers", True)
    env_value = os.getenv("AGY_BRIDGE_EXPOSE_EFFORT_HEADERS")
    return _enabled(env_value if env_value is not None else configured)


def response_headers(ctx_or_outcome: object, client_host: str = "127.0.0.1") -> dict[str, str]:
    if ctx_or_outcome is None or client_host not in ("127.0.0.1", "::1"):
        return {}
    fields = _mapping_fields(ctx_or_outcome)
    if fields is None and isinstance(ctx_or_outcome, Mapping) and not (ctx_or_outcome.get("effort_telemetry") or ctx_or_outcome.get("outcome")):
        return {}
    if not _headers_enabled(ctx_or_outcome):
        return {}
    if fields is not None:
        return {f"X-{key.replace('_', '-').title()}": value for key, value in fields.items()}
    return wire_headers(_outcome(ctx_or_outcome))
