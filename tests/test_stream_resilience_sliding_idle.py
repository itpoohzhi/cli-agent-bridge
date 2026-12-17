"""Наследование sliding_idle_timeout_s от BRIDGE_IDLE_TIMEOUT_S."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.stream_resilience_runtime import (
    MidstreamReplayOrchestrator,
    StreamResilienceConfig,
)

IDLE = "BRIDGE_IDLE_TIMEOUT_S"
SLIDING = "BRIDGE_STREAM_SLIDING_IDLE_TIMEOUT_S"


def _env(
    tmp_path: Path, env: dict[str, str], snapshot: dict[str, object]
) -> dict[str, str]:
    """Возвращает environ с изолированным dynamic_config.json."""
    path = tmp_path / "dynamic_config.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    return {"BRIDGE_DYNAMIC_CONFIG_PATH": str(path), **env}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(IDLE, raising=False)
    monkeypatch.delenv(SLIDING, raising=False)


@pytest.mark.parametrize("source", ["env", "json"])
def test_sliding_idle_inherits_idle_timeout_and_arms_window(
    tmp_path: Path, source: str
) -> None:
    env, snap = ({IDLE: "1050"}, {}) if source == "env" else ({}, {IDLE: 1050})
    config = StreamResilienceConfig.from_env(_env(tmp_path, env, snap))
    assert config.idle_timeout_s == 1050.0
    assert config.sliding_idle_timeout_s == 1050.0
    orchestrator = MidstreamReplayOrchestrator(config, clock=lambda: 100.0)
    window = orchestrator.arm_attempt(5000.0)
    assert window.record_signal("content", "chunk", 110.0) is True
    assert window.current_deadline() == 110.0 + 1050.0


def test_explicit_env_sliding_idle_wins(tmp_path: Path) -> None:
    env = {IDLE: "1050", SLIDING: "600"}
    config = StreamResilienceConfig.from_env(_env(tmp_path, env, {}))
    assert config.sliding_idle_timeout_s == 600.0


def test_explicit_json_sliding_idle_wins(tmp_path: Path) -> None:
    snap = {IDLE: 1050, "sliding_idle_timeout_s": 450}
    config = StreamResilienceConfig.from_env(_env(tmp_path, {}, snap))
    assert config.sliding_idle_timeout_s == 450.0


def test_defaults_stay_300(tmp_path: Path) -> None:
    config = StreamResilienceConfig.from_env(_env(tmp_path, {}, {}))
    assert config.sliding_idle_timeout_s == 300.0
    assert StreamResilienceConfig().sliding_idle_timeout_s == 300.0
