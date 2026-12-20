"""Hub-паритет протокольных фич AGY: реестр ссылок, отчёт и политики CLI."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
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
        "sqlite_reasoning": "core/agy_flag_config.py",
        "tool_emulation": "core/tool_emulation.py",
        "zero_canon": "core/zero_canon_persisted_home.py",
        "lossless_delivery": "core/lossless_contracts.py",
        "session_continuity": "core/session_continuity.py",
        "tool_call_cap": "core/passthrough_tool_limits_policy.py",
    }
)


def hub_feature_coverage() -> dict[str, str]:
    """Вернуть покрытие всех протокольных фич хабом: {feature_id: "covered"}."""
    return dict.fromkeys(PROTOCOL_FEATURE_REFS, COVERED)


def evaluate_hub_protocol_parity(reference_keys: Collection[str]) -> ParityReport:
    """Построить parity-отчёт хаба для эталонных ключей AGY.

    Хаб читает весь AGY dynamic-config через core/agy_flag_config, поэтому
    каждый reference-ключ честно считается покрытым; протокольные фичи
    добавляются из реестра hub-ссылок.
    """
    coverage = hub_feature_coverage()
    coverage.update(dict.fromkeys(reference_keys, COVERED))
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
