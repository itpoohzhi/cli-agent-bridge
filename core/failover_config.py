"""Load a validated, immutable snapshot of pool failover policy."""

from __future__ import annotations

import math
import os
from collections.abc import Collection, Hashable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Final, cast, get_type_hints, override

import yaml
from yaml.nodes import MappingNode

from core.route_health_policy import RetryBudgetConfig, normalize_model_route, validate_retry_config

_CONFIG_ENV: Final = "BRIDGE_POOL_FAILOVER_CONFIG"
_QUEUE_CLASS_NAMES: Final = ("A", "B", "C")
MAX_QUEUE_CLASS_DEPTH: Final = 1024
MAX_UNCLAIMED_RELEASE_HISTORY: Final = MAX_QUEUE_CLASS_DEPTH * len(_QUEUE_CLASS_NAMES)


class FailoverConfigError(ValueError):
    """The failover configuration could not be loaded or validated."""


@dataclass(frozen=True)
class FailoverFlags:
    m0_shadow_enabled: bool
    m1_presend_failover_enabled: bool
    m2_queue_enabled: bool
    m3_stale_grace_enabled: bool
    m4_break_glass_enabled: bool


@dataclass(frozen=True)
class FailoverBudgets:
    split_reserve_next_hop_s: float
    split_reserve_terminal_s: float
    retry_after_jitter_pct: float
    disconnect_poll_s: float = 0.25


@dataclass(frozen=True)
class QueueClassConfig:
    models: tuple[str, ...]
    max_depth: int
    wait_cap_s: float
    priority: int


@dataclass(frozen=True)
class HysteresisConfig:
    min_completions: int
    ema_alpha: float
    trip_s_eff_gt_s: float
    restore_s_eff_le_s: float
    consecutive_breaches: int


@dataclass(frozen=True)
class OverflowConfig:
    openkodo_overflow_budget: int
    openkodo_deepseek_reserve: int
    dual_hub_step_up_delay_s: float


@dataclass(frozen=True)
class RevocationCacheConfig:
    cooldown_ttl_s: float
    tombstone_max_entries: int


@dataclass(frozen=True)
class BreakGlassConfig:
    enabled: bool
    rpm_limit: int
    max_concurrent: int
    daily_limit: int


@dataclass(frozen=True)
class AlertsConfig:
    dedup_window_s: float
    t1_to_t2_escalation_enabled: bool
    class_ab_503_enabled: bool
    class_c_503_enabled: bool


@dataclass(frozen=True)
class FailoverConfig:
    flags: FailoverFlags
    budgets: FailoverBudgets
    queue_classes: Mapping[str, QueueClassConfig]
    hysteresis: HysteresisConfig
    overflow: OverflowConfig
    revocation_cache: RevocationCacheConfig
    break_glass: BreakGlassConfig
    alerts: AlertsConfig


class _ConfigLoader(yaml.SafeLoader):
    @override
    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[Hashable, object]:
        mapping = cast(
            dict[Hashable, object], super().construct_mapping(node, deep=deep)
        )
        entries = cast(list[object], node.value)
        if len(mapping) != len(entries) or any(
            not isinstance(key, str) for key in mapping
        ):
            raise FailoverConfigError("YAML mapping keys must be unique strings")
        return mapping


def _read_document() -> object:
    configured_path = os.environ.get(_CONFIG_ENV, "config/pool_failover.yaml")
    if not configured_path.strip():
        raise FailoverConfigError(f"{_CONFIG_ENV} must name a YAML file")
    path = Path(__file__).absolute().parent.parent / configured_path
    try:
        if not path.is_file():
            raise FileNotFoundError("Expected a regular YAML file")
        content = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise FailoverConfigError(f"Cannot read failover config: {path}") from exc
    try:
        return cast(object, yaml.load(content, Loader=_ConfigLoader))
    except FailoverConfigError:
        raise
    except (yaml.YAMLError, ValueError, RecursionError, LookupError):
        raise FailoverConfigError(f"Invalid failover YAML: {path}") from None


def _mapping(value: object, location: str) -> Mapping[object, object]:
    if isinstance(value, dict):
        return cast(dict[object, object], value)
    raise FailoverConfigError(f"{location} must be a mapping")


def _parse_field(value: object, expected: object, location: str) -> object:
    if expected == tuple[str, ...]:
        if isinstance(value, list):
            items = cast(list[object], value)
            if all(isinstance(item, str) for item in items):
                return tuple(items)
        raise FailoverConfigError(f"{location} must be a list of strings")
    # YAML пишет целые секунды без точки; bool подклассом int здесь не считается.
    if expected is float and type(value) is int:
        try:
            value = float(value)
        except OverflowError:
            raise FailoverConfigError(f"{location} must be finite") from None
    if not isinstance(expected, type) or type(value) is not expected:
        raise FailoverConfigError(f"{location} must be {expected}")
    if isinstance(value, float) and not math.isfinite(value):
        raise FailoverConfigError(f"{location} must be finite")
    return value


def _required(data: Mapping[object, object], key: str, prefix: str = "") -> object:
    if key not in data:
        raise FailoverConfigError(f"Missing required key: {prefix}{key}")
    return data[key]


def _reject_unknown(
    data: Mapping[object, object], allowed: Collection[str], location: str
) -> None:
    unknown = sorted(str(key) for key in data if key not in allowed)
    if unknown:
        raise FailoverConfigError(f"Unknown keys in {location}: {', '.join(unknown)}")


def _parse_section[T](
    source: Mapping[object, object], name: str, section_type: type[T], prefix: str = ""
) -> T:
    location = f"{prefix}{name}"
    data = _mapping(_required(source, name, prefix), location)
    annotations: dict[str, object] = get_type_hints(section_type)
    _reject_unknown(data, annotations, location)
    prefix = f"{location}."
    # Поле с дефолтом в датаклассе остаётся атрибутом класса и может отсутствовать.
    return section_type(
        **{
            key: _parse_field(_required(data, key, prefix), expected, f"{prefix}{key}")
            for key, expected in annotations.items()
            if key in data or not hasattr(section_type, key)
        }
    )


def _parse_config(document: object) -> FailoverConfig:
    root = _mapping(document, "Failover config")
    _reject_unknown(root, get_type_hints(FailoverConfig), "Failover config")
    classes = _mapping(_required(root, "queue_classes"), "queue_classes")
    _reject_unknown(classes, _QUEUE_CLASS_NAMES, "queue_classes")
    return FailoverConfig(
        flags=_parse_section(root, "flags", FailoverFlags),
        budgets=_parse_section(root, "budgets", FailoverBudgets),
        queue_classes=MappingProxyType(
            {
                name: _parse_section(classes, name, QueueClassConfig, "queue_classes.")
                for name in _QUEUE_CLASS_NAMES
            }
        ),
        hysteresis=_parse_section(root, "hysteresis", HysteresisConfig),
        overflow=_parse_section(root, "overflow", OverflowConfig),
        revocation_cache=_parse_section(root, "revocation_cache", RevocationCacheConfig),
        break_glass=_parse_section(root, "break_glass", BreakGlassConfig),
        alerts=_parse_section(root, "alerts", AlertsConfig),
    )


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise FailoverConfigError(message)


def _require_positive(section: object, location: str, *names: str) -> None:
    for name in names:
        _require(getattr(section, name) > 0, f"{location}.{name} must be positive")


def _validate_budgets(budgets: FailoverBudgets, retry_cfg: RetryBudgetConfig) -> None:
    minimum_next_hop = Decimal(str(retry_cfg.min_attempt_budget_s)) + Decimal("1.0")
    _require(
        Decimal(str(budgets.split_reserve_next_hop_s)) >= minimum_next_hop,
        "budgets.split_reserve_next_hop_s must cover min_attempt_budget_s plus 1.0 s",
    )
    reserves = ("split_reserve_next_hop_s", "split_reserve_terminal_s")
    _require_positive(budgets, "budgets", *reserves, "disconnect_poll_s")
    _require(budgets.disconnect_poll_s <= 5.0, "budgets.disconnect_poll_s must be <= 5.0")
    if not 0.0 <= budgets.retry_after_jitter_pct <= 1.0:
        raise FailoverConfigError("budgets.retry_after_jitter_pct must be in [0, 1]")


def _validate_queue_classes(classes: Mapping[str, QueueClassConfig]) -> None:
    _require(bool(classes), "queue_classes must not be empty")
    priorities: set[int] = set()
    owners: dict[str, str] = {}
    for name, item in classes.items():
        location = f"queue_classes.{name}"
        _require(bool(item.models), f"{location}.models must not be empty")
        _require_positive(item, location, "max_depth", "wait_cap_s", "priority")
        _require(item.max_depth <= MAX_QUEUE_CLASS_DEPTH, f"{location}.max_depth must be <= {MAX_QUEUE_CLASS_DEPTH}")
        _require(item.priority not in priorities, f"{location}.priority must be unique")
        priorities.add(item.priority)
        for model in item.models:
            try:
                key = normalize_model_route(model).canonical_model.lower()
            except ValueError as exc:
                raise FailoverConfigError(f"{location}.models: {exc}") from exc
            if owners.setdefault(key, name) != name:
                raise FailoverConfigError(f"{location}.models overlaps another queue class: {model}")


def _validate_hysteresis(hysteresis: HysteresisConfig) -> None:
    thresholds = ("trip_s_eff_gt_s", "restore_s_eff_le_s")
    counters = ("min_completions", "consecutive_breaches")
    _require_positive(hysteresis, "hysteresis", *counters, *thresholds)
    _require(0.0 < hysteresis.ema_alpha <= 1.0, "hysteresis.ema_alpha must be in (0, 1]")
    _require(
        hysteresis.restore_s_eff_le_s < hysteresis.trip_s_eff_gt_s,
        "hysteresis.restore_s_eff_le_s must be below trip_s_eff_gt_s",
    )


def _validate_overflow(overflow: OverflowConfig) -> None:
    slots = ("openkodo_overflow_budget", "openkodo_deepseek_reserve")
    for name in (*slots, "dual_hub_step_up_delay_s"):
        _require(getattr(overflow, name) >= 0, f"overflow.{name} must be non-negative")
    _require(
        overflow.openkodo_deepseek_reserve <= overflow.openkodo_overflow_budget,
        "overflow.openkodo_overflow_budget must cover openkodo_deepseek_reserve",
    )


def _reject_unwired_controls(config: FailoverConfig) -> None:
    """Флаг без runtime-потребителя нельзя включить: это был бы молчаливый no-op."""
    controls = {
        "flags.m0_shadow_enabled": config.flags.m0_shadow_enabled,
        "flags.m3_stale_grace_enabled": config.flags.m3_stale_grace_enabled,
        "flags.m4_break_glass_enabled": config.flags.m4_break_glass_enabled,
        "break_glass.enabled": config.break_glass.enabled,
    }
    enabled = ", ".join(f"{name}=true" for name, value in controls.items() if value)
    _require(not enabled, f"unsupported {enabled}; fail-closed (no runtime consumer)")


def _validate_config(config: FailoverConfig, retry_cfg: RetryBudgetConfig) -> None:
    try:
        _ = validate_retry_config(retry_cfg)
    except ValueError as exc:
        raise FailoverConfigError(f"Invalid retry budget: {exc}") from exc
    _reject_unwired_controls(config)
    _validate_budgets(config.budgets, retry_cfg)
    _validate_queue_classes(config.queue_classes)
    min_wait = min(item.wait_cap_s for item in config.queue_classes.values())
    if config.budgets.disconnect_poll_s > min_wait:
        raise FailoverConfigError("budgets.disconnect_poll_s must not exceed wait_cap_s")
    _validate_hysteresis(config.hysteresis)
    _validate_overflow(config.overflow)
    cache_limits = ("cooldown_ttl_s", "tombstone_max_entries")
    _require_positive(config.revocation_cache, "revocation_cache", *cache_limits)
    glass_limits = ("rpm_limit", "max_concurrent", "daily_limit")
    _require_positive(config.break_glass, "break_glass", *glass_limits)
    _require_positive(config.alerts, "alerts", "dedup_window_s")


def load_failover_config(*, retry_cfg: RetryBudgetConfig | None = None) -> FailoverConfig:
    """Read the config afresh. Resolve relative paths from the project root."""
    config = _parse_config(_read_document())
    _validate_config(config, retry_cfg if retry_cfg is not None else RetryBudgetConfig())
    return config
