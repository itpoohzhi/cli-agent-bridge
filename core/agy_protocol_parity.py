"""Hub-паритет протокольных фич AGY: реестр ссылок, отчёт и политики CLI."""

from __future__ import annotations

import ast
import importlib
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from core.agy_parity_gate import evaluate_parity

if TYPE_CHECKING:
    from core.agy_parity_gate import ParityReport

COVERED = "covered"
FORBIDDEN_CLI_FLAG = "-p"

PROTOCOL_FEATURE_REFS: Mapping[str, str] = MappingProxyType(
    {
        "ban_dash_p": "core/agy_protocol_parity.py:sanitize_cli_flags",
        "effort_required": "core/agy_protocol_parity.py:require_effort_level",
        "sqlite_reasoning": "core/agy_reasoning_flags.py:resolve_sqlite_reasoning_flag",
        "tool_emulation": "core/tool_emulation.py",
        "zero_canon": "core/zero_canon_persisted_home.py",
        "lossless_delivery": "core/lossless_contracts.py",
        "session_continuity": "core/session_continuity.py",
        "tool_call_cap": "core/passthrough_tool_limits_policy.py",
    }
)


def _reference_is_available(reference: str) -> bool:
    """Проверить импортируемость модуля и наличие опционального символа."""
    module_path, separator, symbol = reference.partition(":")
    module_name = module_path.removesuffix(".py").replace("/", ".")
    try:
        module = importlib.import_module(module_name)
        if separator:
            getattr(module, symbol)
    except (ImportError, AttributeError):
        return False
    return True


# Свидетельство подключения контракта на agy-пути хаба: модуль-потребитель,
# чей исход обязан использовать реализацию фичи. Пустой кортеж — подключение
# не подтверждено: фича остаётся unknown и держит гейт красным (AD-001).
PROTOCOL_FEATURE_WIRING: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        # sanitize_cli_flags не подключён к сборке argv на agy-пути — unknown до подключения.
        "ban_dash_p": (),
        # require_effort_level не подключён к обработке запросов — unknown до подключения.
        "effort_required": (),
        # AgyRuntime создаёт runner и передаёт его эффекты в поток хода. Чтение флага
        # здесь не указано: его делает и health_snapshot, а для covered хватает одной ссылки.
        "sqlite_reasoning": (
            "adapters/agy_runtime.py:AgyReasoningRunner",
            "adapters/agy_runtime.py:handle_runner_effects",
        ),
        "tool_emulation": ("server.py:tool_emulation",),
        "zero_canon": (
            "core/stdio_resident/pool_tier_policy.py:zero_canon_fs",
            "core/stdio_resident/proxy_policy.py:zero_canon",
        ),
        "lossless_delivery": (
            "adapters/stdio_drivers/agy_driver.py:lossless_contracts",
        ),
        # session_continuity не подключён на agy-пути — unknown до подключения.
        "session_continuity": (),
        # tool_call_cap: passthrough-адаптер не участвует в нативном kind: agy;
        # подтверждение только после подключения политики в agy_adapter/agy_driver.
        "tool_call_cap": (),
    }
)


def _import_uses_name(node: ast.AST, name: str) -> bool:
    """Проверить совпадение имени или as-имени любого alias импорта."""
    if not isinstance(node, (ast.Import, ast.ImportFrom)):
        return False
    return any(alias.name == name or alias.asname == name for alias in node.names)


def _node_uses_name(node: ast.AST, name: str) -> bool:
    """Проверить, что узел AST использует имя реализации."""
    if isinstance(node, ast.Name) and node.id == name:
        return True
    if isinstance(node, ast.Attribute) and node.attr == name:
        return True
    if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] == name:
        return True
    return _import_uses_name(node, name)


def _wiring_verified(wiring_ref: str) -> bool:
    """Проверить AST-использование имени реализации в модуле-потребителе."""
    path, _, name = wiring_ref.partition(":")
    source_path = Path(__file__).resolve().parent.parent / path
    try:
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return False
    return any(_node_uses_name(node, name) for node in ast.walk(tree))


def hub_feature_coverage() -> dict[str, str]:
    """Вернуть покрытие фич с реализацией И подтверждённым wiring на agy-пути хаба."""
    return {
        feature_id: COVERED
        for feature_id, reference in PROTOCOL_FEATURE_REFS.items()
        if _reference_is_available(reference)
        and any(
            _wiring_verified(w) for w in PROTOCOL_FEATURE_WIRING.get(feature_id, ())
        )
    }


def verified_reference_keys() -> frozenset[str]:
    """Вернуть reference-ключи, подтверждённые реальными потребителями хаба."""
    from core.agy_flag_config import AGY_MAX_TOOL_CALLS_ENV, _TURN_FLAG_KEYS
    from core.agy_zero_canon import AGY_ZERO_CANON_FLAG

    # Literal потребителя: core/lossless_contracts.py:222.
    return frozenset(
        (
            *_TURN_FLAG_KEYS,
            AGY_MAX_TOOL_CALLS_ENV,
            AGY_ZERO_CANON_FLAG,
            "lossless_delivery_enabled",
        )
    )


def evaluate_hub_protocol_parity(reference_keys: Collection[str]) -> ParityReport:
    """Построить fail-closed parity-отчёт хаба для эталонных ключей AGY.

    Coverage протокольных фич верифицируется импортом ссылок реестра;
    reference-ключи подтверждаются только реестром verified_reference_keys().
    Неподтверждённые ключи остаются unknown и держат гейт красным.
    """
    coverage = hub_feature_coverage()
    verified = verified_reference_keys()
    for key in reference_keys:
        if key in verified:
            coverage[key] = COVERED
    return evaluate_parity(reference_keys, coverage)


def sanitize_cli_flags(flags: Sequence[str]) -> tuple[str, ...]:
    """Убрать флаг -p (баг agy 1.3.1); остальные элементы остаются как есть.

    Удаляются только элементы, в точности равные "-p"; подстроки и другие
    флаги (например, --prompt-file) не затрагиваются.
    """
    return tuple(flag for flag in flags if flag != FORBIDDEN_CLI_FLAG)


def require_effort_level(effort: str | None) -> str:
    """Вернуть уровень effort или выбросить ValueError (fail-closed).

    None, пустая и состоящая из пробелов строка считаются отсутствием уровня.
    """
    if effort is None or not effort.strip():
        raise ValueError("effort_level_required")
    return effort
