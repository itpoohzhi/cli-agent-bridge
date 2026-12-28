"""Общие типы и политика выбора режима графа."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

LAYERS: tuple[str, ...] = ("L1", "L2")
DEFAULT_MODES: tuple[str, ...] = ("off", "direct")
DEFAULT_MODE = "direct"
TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
DEFAULT_MODE_ENV_VAR = "DEP_GRAPH_MODE"
DEFAULT_KILL_SWITCH_ENV_VAR = "DEP_GRAPH_KILL_SWITCH"


@dataclass(frozen=True)
class ModeDecision:
    """Запрошенный и действующий режимы с указанием источника."""

    requested: str
    effective: str
    kill_switched: bool
    source: str


@dataclass(frozen=True)
class ScanFailure:
    """Ошибка чтения или синтаксиса при сканировании файла."""

    path: str
    kind: str
    owner: str
    detail: str = ""


@dataclass(frozen=True)
class ModeConfig:
    """Допустимые режимы и имена переменных окружения."""

    modes: Sequence[str] = DEFAULT_MODES
    default_mode: str = DEFAULT_MODE
    mode_env_var: str = DEFAULT_MODE_ENV_VAR
    kill_switch_env_var: str = DEFAULT_KILL_SWITCH_ENV_VAR


_DEFAULT_CONFIG = ModeConfig()


@dataclass(frozen=True)
class GraphHooks:
    """Переопределения индекса владельцев и распознавания тестов."""

    owners_for_tracked: Callable[[Sequence[str], Sequence[str]], tuple[set[str], dict[str, str]]] | None = None
    is_test: Callable[[str], bool] | None = None


@dataclass(frozen=True)
class GraphPayload:
    """Состояние для восстановления графа без повторного разбора AST."""

    files: list[str]
    deps: dict[str, dict[str, list[str]]]
    edge_kinds: list[tuple[str, str, list[str]]]
    stats: dict[str, int]
    unresolved_dyn: list[tuple[str, int, str]]
    scan_failures: list[ScanFailure]
    build_s: float


def is_test_file(name: str) -> bool:
    """Проверить имя файла по умолчанию для pytest."""
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def has_python_changes(changed: Sequence[str]) -> bool:
    """Проверить наличие путей с расширением Python с учётом регистра."""
    return any(path.endswith(".py") for path in changed)


def resolve_mode_decision(
    cli_mode: str | None,
    env: Mapping[str, str] | None = None,
    *,
    config: ModeConfig = _DEFAULT_CONFIG,
) -> ModeDecision:
    """Выбрать режим с приоритетом аварийного отключения над проверкой."""
    source_env = os.environ if env is None else env
    kill_on = source_env.get(config.kill_switch_env_var, "").strip().lower() in TRUTHY_VALUES
    if cli_mode is not None:
        src, requested, source_name = "cli", cli_mode, "--dep-graph-mode"
    elif env_val := source_env.get(config.mode_env_var, "").strip().lower():
        src, requested, source_name = "env", env_val, config.mode_env_var
    else:
        src, requested, source_name = "default", config.default_mode, config.mode_env_var

    if kill_on:
        return ModeDecision(requested, "off", True, src)
    if requested not in config.modes:
        raise ValueError(f"{source_name}: expected {', '.join(config.modes)}, got {requested!r}")
    return ModeDecision(requested, requested, False, src)


def select_incomplete_scan_failures(
    failures: Sequence[ScanFailure], affected_owners: set[str]
) -> tuple[ScanFailure, ...]:
    """Отобрать ошибки владельцев и корневого conftest.py."""
    return tuple(
        failure
        for failure in failures
        if failure.owner in affected_owners
        or (not failure.owner and failure.path == "conftest.py")
    )
