"""Конфигурируемая политика ремонта JSON-кавычек и kill-switch HTTP 502 SSE-маркера."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from core.recovery_flags import (
    CONFIG_MAX_BYTES_ENV,
    CONFIG_PATH_ENV,
    DEFAULT_CONFIG_MAX_BYTES,
    DEFAULT_CONFIG_PATH,
    INVALID,
    TRUE_VALUES,
    load_config,
    read_tool_json_repair_enabled,
)

MAX_QUOTE_CANDIDATES_KEY: Final[str] = "BRIDGE_TOOL_JSON_MAX_QUOTE_CANDIDATES"
MAX_VERIFY_CHARS_KEY: Final[str] = "BRIDGE_TOOL_JSON_MAX_VERIFY_CHARS"
VERIFY_BUDGET_MULTIPLIER_KEY: Final[str] = "BRIDGE_TOOL_JSON_VERIFY_BUDGET_MULTIPLIER"
MAX_NESTING_DEPTH_KEY: Final[str] = "BRIDGE_TOOL_JSON_MAX_NESTING_DEPTH"
MAX_ODD_CLOSE_CANDIDATES_KEY: Final[str] = "BRIDGE_TOOL_JSON_MAX_ODD_CLOSE_CANDIDATES"
MAX_TAIL_PROBE_CHARS_KEY: Final[str] = "BRIDGE_TOOL_JSON_MAX_TAIL_PROBE_CHARS"
CASE6_SIBLING_GUARD_KEY: Final[str] = "BRIDGE_TOOL_JSON_CASE6_SIBLING_GUARD_ENABLED"
TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY: Final[str] = (
    "BRIDGE_TOOL_PARSE_ERROR_HTTP502_MESSAGE_ENABLED"
)

_FALSE_VALUES: Final[tuple[str, ...]] = ("0", "false", "no", "off")
_MAX_CONFIG_BYTES_CAP: Final[int] = 16 * 1024 * 1024
_BOUNDS: Final[dict[str, tuple[int, int]]] = {
    MAX_QUOTE_CANDIDATES_KEY: (16, 4096),
    MAX_VERIFY_CHARS_KEY: (4096, 1048576),
    VERIFY_BUDGET_MULTIPLIER_KEY: (1, 32),
    MAX_NESTING_DEPTH_KEY: (4, 128),
    MAX_ODD_CLOSE_CANDIDATES_KEY: (1, 128),
    MAX_TAIL_PROBE_CHARS_KEY: (256, 65536),
}


@dataclass(frozen=True, slots=True)
class ToolJsonRepairPolicy:
    """Параметры бюджетов и защит ремонта неэкранированных кавычек в tool_call."""

    max_quote_candidates: int = 512
    max_verify_chars: int = 65536
    verify_budget_multiplier: int = 4
    max_nesting_depth: int = 32
    max_odd_close_candidates: int = 16
    max_tail_probe_chars: int = 4096
    case6_sibling_guard_enabled: bool = True


DEFAULT_TOOL_JSON_REPAIR_POLICY: Final[ToolJsonRepairPolicy] = ToolJsonRepairPolicy()


def _resolve_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _resolve_config_path(env: Mapping[str, str], config_path: Path | None) -> Path:
    if config_path is not None:
        return config_path
    override = env.get(CONFIG_PATH_ENV, "").strip()
    return Path(override or os.path.expanduser(DEFAULT_CONFIG_PATH))


def _resolve_max_bytes(env: Mapping[str, str]) -> int:
    try:
        value = int(env.get(CONFIG_MAX_BYTES_ENV, "").strip())
    except ValueError:
        return DEFAULT_CONFIG_MAX_BYTES
    return value if 0 < value <= _MAX_CONFIG_BYTES_CAP else DEFAULT_CONFIG_MAX_BYTES


def _load_dynamic_config(
    env: Mapping[str, str], config_path: Path | None
) -> dict[str, object] | bool | None:
    return load_config(_resolve_config_path(env, config_path), _resolve_max_bytes(env))


def _parse_clamped_int(raw: object, lo: int, hi: int) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return max(lo, min(hi, raw))
    if isinstance(raw, str):
        trimmed = raw.strip()
        if not trimmed:
            return None
        try:
            parsed = int(trimmed)
        except ValueError:
            return None
        return max(lo, min(hi, parsed))
    return None


def _parse_bool_strict(raw: object) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in TRUE_VALUES:
            return True
        if norm in _FALSE_VALUES:
            return False
    return None


def _read_int(
    key: str,
    default: int,
    env: Mapping[str, str],
    cfg: dict[str, object] | bool | None,
) -> int:
    lo, hi = _BOUNDS[key]
    if isinstance(cfg, dict) and key in cfg:
        parsed_cfg = _parse_clamped_int(cfg[key], lo, hi)
        if parsed_cfg is not None:
            return parsed_cfg
    parsed_env = _parse_clamped_int(env.get(key, ""), lo, hi)
    return parsed_env if parsed_env is not None else default


def _read_bool(
    key: str,
    default: bool,
    env: Mapping[str, str],
    cfg: dict[str, object] | bool | None,
) -> bool:
    if isinstance(cfg, dict) and key in cfg:
        parsed_cfg = _parse_bool_strict(cfg[key])
        if parsed_cfg is not None:
            return parsed_cfg
    parsed_env = _parse_bool_strict(env.get(key, ""))
    return parsed_env if parsed_env is not None else default


def read_tool_json_repair_policy(
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
) -> ToolJsonRepairPolicy:
    """Читает `ToolJsonRepairPolicy` с приоритетом `dynamic_config.json > env > default`."""
    values = _resolve_env(env)
    cfg = _load_dynamic_config(values, config_path)
    base = DEFAULT_TOOL_JSON_REPAIR_POLICY
    return ToolJsonRepairPolicy(
        max_quote_candidates=_read_int(MAX_QUOTE_CANDIDATES_KEY, base.max_quote_candidates, values, cfg),
        max_verify_chars=_read_int(MAX_VERIFY_CHARS_KEY, base.max_verify_chars, values, cfg),
        verify_budget_multiplier=_read_int(VERIFY_BUDGET_MULTIPLIER_KEY, base.verify_budget_multiplier, values, cfg),
        max_nesting_depth=_read_int(MAX_NESTING_DEPTH_KEY, base.max_nesting_depth, values, cfg),
        max_odd_close_candidates=_read_int(MAX_ODD_CLOSE_CANDIDATES_KEY, base.max_odd_close_candidates, values, cfg),
        max_tail_probe_chars=_read_int(MAX_TAIL_PROBE_CHARS_KEY, base.max_tail_probe_chars, values, cfg),
        case6_sibling_guard_enabled=_read_bool(CASE6_SIBLING_GUARD_KEY, base.case6_sibling_guard_enabled, values, cfg),
    )


def read_tool_parse_error_http502_message_enabled(
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
) -> bool:
    """Kill-switch маркера `(HTTP 502)` в SSE error message (default False, fail-closed)."""
    values = _resolve_env(env)
    cfg = _load_dynamic_config(values, config_path)
    if cfg is INVALID:
        return False
    if isinstance(cfg, dict) and TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY in cfg:
        return _parse_bool_strict(cfg[TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY]) is True
    return values.get(TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY, "").strip().lower() in TRUE_VALUES


def read_tool_json_repair_enabled_ssot(
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
) -> bool:
    """Единый SSOT-фасад kill-switch `BRIDGE_TOOL_JSON_REPAIR_ENABLED` (default False)."""
    return read_tool_json_repair_enabled(env=env, config_path=config_path)
