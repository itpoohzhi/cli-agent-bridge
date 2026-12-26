"""Pure policy for the SQLite reasoning opt-in and environment veto."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

SQLITE_REASONING_JSON_KEY: Final[str] = "SQLITE_REASONING_ENABLED"
SQLITE_REASONING_ENV_KEY: Final[str] = "AGY_SQLITE_REASONING_ENABLED"


@dataclass(frozen=True, slots=True)
class SqliteReasoningFlagDecision:
    enabled: bool
    reason: str
    mode: Literal["active", "off"]
    json_enabled: bool
    env_permits: bool


def env_permits_sqlite_reasoning(env_value: str | None) -> tuple[bool, str]:
    if env_value is None:
        return True, "env_unset"
    value = env_value.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True, "env_enabled"
    if value in {"0", "false", "no", "off"}:
        return False, "env_disabled"
    return False, "env_invalid"


def _json_policy(
    snapshot: Mapping[str, object] | None, snapshot_corrupt: bool
) -> tuple[bool, str]:
    if snapshot_corrupt:
        return False, "json_corrupt"
    if snapshot is None:
        return False, "json_missing"
    if not isinstance(snapshot, Mapping):
        return False, "json_invalid_type"
    missing = object()
    value = snapshot.get(SQLITE_REASONING_JSON_KEY, missing)
    if value is missing:
        return False, "json_missing"
    if type(value) is not bool:
        return False, "json_invalid_type"
    if not value:
        return False, "json_disabled"
    return True, "enabled"


def resolve_sqlite_reasoning_flag(
    snapshot: Mapping[str, object] | None,
    env_value: str | None = None,
    *,
    snapshot_corrupt: bool = False,
) -> SqliteReasoningFlagDecision:
    """Report both inputs independently, giving JSON failures precedence."""
    json_enabled, reason = _json_policy(snapshot, snapshot_corrupt)
    env_permits, env_reason = env_permits_sqlite_reasoning(env_value)
    enabled = json_enabled and env_permits
    return SqliteReasoningFlagDecision(
        enabled=enabled,
        reason=env_reason if json_enabled and not env_permits else reason,
        mode="active" if enabled else "off",
        json_enabled=json_enabled,
        env_permits=env_permits,
    )
