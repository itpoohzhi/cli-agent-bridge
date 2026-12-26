"""Load a validated, immutable snapshot of pool failover policy."""

from __future__ import annotations

import math
import os
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Final, cast, get_type_hints, override

import yaml
from yaml.nodes import MappingNode

from core.route_health_policy import RetryBudgetConfig, validate_retry_config

_CONFIG_ENV: Final = "BRIDGE_POOL_FAILOVER_CONFIG"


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
    if not isinstance(expected, type) or type(value) is not expected:
        raise FailoverConfigError(f"{location} must be {expected}")
    if isinstance(value, float) and not math.isfinite(value):
        raise FailoverConfigError(f"{location} must be finite")
    return value


def _required(data: Mapping[object, object], key: str, prefix: str = "") -> object:
    if key not in data:
        raise FailoverConfigError(f"Missing required key: {prefix}{key}")
    return data[key]


def _parse_section[T](raw: object, section_type: type[T], location: str) -> T:
    data = _mapping(raw, location)
    annotations: dict[str, object] = get_type_hints(section_type)
    prefix = f"{location}."
    return section_type(
        **{
            key: _parse_field(_required(data, key, prefix), expected, f"{prefix}{key}")
            for key, expected in annotations.items()
        }
    )


def _parse_config(document: object) -> FailoverConfig:
    root = _mapping(document, "Failover config")
    classes = _mapping(_required(root, "queue_classes"), "queue_classes")
    return FailoverConfig(
        flags=_parse_section(_required(root, "flags"), FailoverFlags, "flags"),
        budgets=_parse_section(_required(root, "budgets"), FailoverBudgets, "budgets"),
        queue_classes=MappingProxyType(
            {
                name: _parse_section(
                    _required(classes, name, "queue_classes."),
                    QueueClassConfig,
                    f"queue_classes.{name}",
                )
                for name in ("A", "B", "C")
            }
        ),
        hysteresis=_parse_section(
            _required(root, "hysteresis"), HysteresisConfig, "hysteresis"
        ),
        overflow=_parse_section(
            _required(root, "overflow"), OverflowConfig, "overflow"
        ),
        revocation_cache=_parse_section(
            _required(root, "revocation_cache"),
            RevocationCacheConfig,
            "revocation_cache",
        ),
        break_glass=_parse_section(
            _required(root, "break_glass"), BreakGlassConfig, "break_glass"
        ),
        alerts=_parse_section(_required(root, "alerts"), AlertsConfig, "alerts"),
    )


def _validate_config(config: FailoverConfig, retry_cfg: RetryBudgetConfig) -> None:
    try:
        _ = validate_retry_config(retry_cfg)
    except ValueError as exc:
        raise FailoverConfigError(f"Invalid retry budget: {exc}") from exc
    minimum_next_hop = Decimal(str(retry_cfg.min_attempt_budget_s)) + Decimal("1.0")
    if Decimal(str(config.budgets.split_reserve_next_hop_s)) < minimum_next_hop:
        raise FailoverConfigError(
            "budgets.split_reserve_next_hop_s must cover min_attempt_budget_s plus 1.0 s"
        )
    if config.budgets.split_reserve_terminal_s <= 0:
        raise FailoverConfigError("budgets.split_reserve_terminal_s must be positive")
    if config.hysteresis.restore_s_eff_le_s >= config.hysteresis.trip_s_eff_gt_s:
        raise FailoverConfigError(
            "hysteresis.restore_s_eff_le_s must be below trip_s_eff_gt_s"
        )
    if (
        config.overflow.openkodo_overflow_budget
        < config.overflow.openkodo_deepseek_reserve
    ):
        raise FailoverConfigError(
            "overflow.openkodo_overflow_budget must cover openkodo_deepseek_reserve"
        )


def load_failover_config(
    *, retry_cfg: RetryBudgetConfig | None = None
) -> FailoverConfig:
    """Read the config afresh. Resolve relative paths from the project root."""
    config = _parse_config(_read_document())
    _validate_config(
        config, retry_cfg if retry_cfg is not None else RetryBudgetConfig()
    )
    return config
