"""Unit tests for core.model_blocks_ssot _limits_models format handling."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core import model_blocks_ssot as ssot


def test_limits_models_mapping_and_list_formats(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """_limits_models поддерживает dict в references/limits.json, list в fleet.json и fail-closed фолбэк."""
    fake_mod = tmp_path / "core" / "model_blocks_ssot.py"
    fake_mod.parent.mkdir(parents=True)
    limits_path = tmp_path / "references" / "limits.json"
    limits_path.parent.mkdir(parents=True)
    limits_path.write_text(json.dumps({"models": {"custom-max": {}, "qwen4-max": {}}}), encoding="utf-8")

    try:
        monkeypatch.setattr(ssot, "__file__", str(fake_mod), raising=False)
        ssot._protected_base_models.cache_clear()
        assert ssot._limits_models() == {"custom-max": {}, "qwen4-max": {}}
        assert ssot.strip_effort("custom-max") == "custom-max"
        assert ssot.strip_effort("other-max") == "other"

        limits_path.unlink()
        (tmp_path / "fleet.json").write_text(
            json.dumps({"models": [{"id": "fleet-max"}, {"id": "other-high"}]}), encoding="utf-8"
        )
        ssot._protected_base_models.cache_clear()
        assert ssot._limits_models() == {"fleet-max": {"id": "fleet-max"}, "other-high": {"id": "other-high"}}
        assert ssot.strip_effort("fleet-max") == "fleet-max"
        assert ssot.strip_effort("qwen4-max") == "qwen4"

        (tmp_path / "fleet.json").unlink()
        ssot._protected_base_models.cache_clear()
        assert ssot._limits_models() == {}
        assert ssot.strip_effort("qwen4-max") == "qwen4"
        assert ssot.strip_effort("fleet-max") == "fleet"
    finally:
        monkeypatch.undo()
        ssot._protected_base_models.cache_clear()
