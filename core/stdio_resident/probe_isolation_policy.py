"""Закрытый allowlist драйверов для изолированного Zero-Canon probe."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast
# pyright: reportAny=false, reportExplicitAny=false

SUPPRESSED_TOOLS_PROFILE = "tools-suppressed"
DEFAULT_SLOT_PROFILE = "default"
VERIFIED_ZERO_CANON_DRIVER_IDENTITIES: frozenset[tuple[str, str, str]] = frozenset({
    ("core.stdio_resident.claude_driver", "ClaudeStreamJsonDriver", "claude-stream-json"),
    ("adapters.stdio_drivers.qoder_driver", "QoderAcpDriver", "qoder-acp"),
    ("core.stdio_resident.codex_driver", "CodexAppServerV2Driver", "codex-app-server-v2"),
    # Verified: `build_zero_canon_argv` force-sets `--preset empty` (zero registered tool
    # capabilities, including web tools); `build_zero_canon_env` roots HOME under the Zero-Canon
    # `zc-*` directory (`ZeroCanonIsolation.env()` fail-closes on any standard-HOME leak); the
    # resident baseline argv (always active, not just Zero-Canon) additionally carries
    # `--disable-write --disable-shell --disable-request-user-input --no-session-log`. Combined
    # with the generic stdio_resident probe contract (`emulate_tools=False`, `tools=None`,
    # `suppress_builtin_tools=True`, `max_tokens=1` -- see `tests/test_sq_probe_backends.py`),
    # this satisfies the isolation bar for unattended background quarantine recovery probes.
    ("adapters.stdio_drivers.muse_driver", "MuseMspDriver", "msp-v1"),
    ("adapters.stdio_drivers.muse_session_lifecycle", "MuseRetainingDriver", "msp-v1"),
})

def has_zero_canon_hooks(driver: object) -> bool:
    """Проверяет оба хука Zero-Canon."""
    return callable(getattr(driver, "build_zero_canon_env", None)) and callable(getattr(driver, "build_zero_canon_argv", None))


def driver_isolation_identity(driver: object) -> tuple[str, str, str]:
    """Возвращает identity драйвера."""
    return (type(driver).__module__, type(driver).__qualname__, str(getattr(getattr(driver, "capabilities", None), "protocol_name", "")))


def resolve_slot_profile_key(driver: object, options: Mapping[str, Any]) -> str | None:
    """Разрешает профиль слота по allowlist."""
    if not has_zero_canon_hooks(driver) or driver_isolation_identity(driver) not in VERIFIED_ZERO_CANON_DRIVER_IDENTITIES:
        return None
    if callable(native := getattr(driver, "slot_profile_key", None)):
        return str(native(options))
    return SUPPRESSED_TOOLS_PROFILE if bool(options.get("suppress_builtin_tools")) else DEFAULT_SLOT_PROFILE


def supports_isolated_probe(driver: object) -> bool:
    """Проверяет изоляцию с подавлением инструментов."""
    return (has_zero_canon_hooks(driver) and driver_isolation_identity(driver) in VERIFIED_ZERO_CANON_DRIVER_IDENTITIES
            and resolve_slot_profile_key(driver, {"suppress_builtin_tools": True}) == SUPPRESSED_TOOLS_PROFILE)


class _ZeroCanonSlotProfileProxy:
    """Добавляет профиль слота верифицированному драйверу."""

    def __init__(self, driver: object) -> None:
        self._driver: object = driver

    def slot_profile_key(self, options: Mapping[str, Any]) -> str:
        """Выбирает профиль слота."""
        return SUPPRESSED_TOOLS_PROFILE if bool(options.get("suppress_builtin_tools")) else DEFAULT_SLOT_PROFILE

    def build_zero_canon_env(self, base_env: Mapping[str, str], root: str) -> dict[str, str]:
        return cast(dict[str, str], getattr(self._driver, "build_zero_canon_env")(base_env, root))

    def build_zero_canon_argv(self, argv: list[str], model: str = "", effort: str = "") -> list[str]:
        return cast(list[str], getattr(self._driver, "build_zero_canon_argv")(argv, model, effort))

    def __getattr__(self, name: str) -> Any:
        """Проксирует остальные атрибуты."""
        return getattr(self._driver, name)


def wrap_for_isolated_probe[T](driver: T) -> T:
    """Оборачивает верифицированный драйвер без профиля."""
    if not supports_isolated_probe(driver):
        raise RuntimeError("driver_not_verified_for_isolated_probe")
    if callable(getattr(driver, "slot_profile_key", None)):
        return driver
    return cast(T, _ZeroCanonSlotProfileProxy(driver))
