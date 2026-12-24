"""Legacy-ключ `IMAGE_FALLBACK_ENABLED` в AGY dynamic config."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from adapters import agy_config


def _resolver(
    monkeypatch: pytest.MonkeyPatch, path: Path, env_value: str | None = None
) -> agy_config.AgyConfigResolver:
    def fixed_path(_release_root: Path, _env: Mapping[str, str]) -> Path:
        return path

    monkeypatch.setattr(agy_config, "resolve_agy_dynamic_config_path", fixed_path)
    env: dict[str, str] = {}
    if env_value is not None:
        env["AGY_IMAGE_FALLBACK_ENABLED"] = env_value
    return agy_config.AgyConfigResolver(path.parent, env)


@pytest.mark.parametrize(
    ("payload", "env_value", "expected"),
    [
        ({"IMAGE_FALLBACK_ENABLED": True}, None, True),
        ({"image_fallback_enabled": False, "IMAGE_FALLBACK_ENABLED": True}, "true", False),
        ({"AGY_IMAGE_FALLBACK_ENABLED": False, "IMAGE_FALLBACK_ENABLED": True}, "true", False),
        ({"IMAGE_FALLBACK_ENABLED": False}, "true", False),
        ({"image_fallback_enabled": False}, "true", False),
        ({}, "true", True),
        ({}, None, False),
        (None, "true", True),
        (None, None, False),
    ],
)
def test_image_fallback_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    payload: dict[str, bool] | None, env_value: str | None, expected: bool,
) -> None:
    path = tmp_path / "dynamic_config.json"
    if payload is not None:
        _ = path.write_text(json.dumps(payload), encoding="utf-8")
    snapshot = _resolver(monkeypatch, path, env_value).snapshot()
    assert snapshot.image_fallback_enabled is expected


def test_reload_picks_up_legacy_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "dynamic_config.json"
    _ = path.write_text("{}", encoding="utf-8")
    resolver = _resolver(monkeypatch, path)
    assert resolver.snapshot().image_fallback_enabled is False
    _ = path.write_text(json.dumps({"IMAGE_FALLBACK_ENABLED": True}), encoding="utf-8")
    assert resolver.reload().ok
    assert resolver.snapshot().image_fallback_enabled is True
