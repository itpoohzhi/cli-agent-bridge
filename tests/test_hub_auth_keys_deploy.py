"""Развертываемость multi-key auth через hub-профиль (Council cycle 4, F-009)."""

from __future__ import annotations

from pathlib import Path

import server


def test_hub_allowlist_has_multi_key_auth_env() -> None:
    """Hub-профиль обязан допускать оба env-ключа multi-key auth."""
    schema = __import__("core.bridge_env_schema", fromlist=["HUB_ALLOWED_COMMON_KEYS"])

    assert schema.HUB_ALLOWED_COMMON_KEYS >= {
        "BRIDGE_HUB_MULTI_KEY_AUTH_ENABLED",
        "BRIDGE_HUB_EXTRA_AUTH_KEYS",
    }


def test_token_cache_full_path_accepts_extra_key_when_enabled(tmp_path: Path) -> None:
    """С флагом и EXTRA_KEYS TokenCache принимает AGY_BRIDGE_KEY; без флага — нет."""
    enabled_env = {
        "BRIDGE_HUB_MULTI_KEY_AUTH_ENABLED": "true",
        "BRIDGE_HUB_EXTRA_AUTH_KEYS": "AGY_BRIDGE_KEY",
        "AGY_BRIDGE_KEY": "agy-secret",
    }
    cache = server.TokenCache(path=tmp_path / "missing-a.env", environ=enabled_env)

    assert cache.is_valid("agy-secret") is True

    disabled_env = {"AGY_BRIDGE_KEY": "agy-secret"}
    cache_off = server.TokenCache(
        path=tmp_path / "missing-b.env", environ=disabled_env
    )

    assert cache_off.is_valid("agy-secret") is False
