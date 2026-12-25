from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.agy_resume_policy import AGY_RESUME_FLAG, agy_resume_enabled


@pytest.fixture(autouse=True)
def _isolated_agy_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv('AGY_BRIDGE_DYNAMIC_CONFIG_PATH', raising=False)
    monkeypatch.delenv('BRIDGE_DYNAMIC_CONFIG_PATH', raising=False)
    monkeypatch.delenv(AGY_RESUME_FLAG, raising=False)
    monkeypatch.setenv('HOME', str(tmp_path))


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding='utf-8')


def _flag_payload(value: bool) -> dict[str, object]:
    return {AGY_RESUME_FLAG: value, 'flags': {AGY_RESUME_FLAG: value}}


def _use_agy_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload: object) -> Path:
    path = tmp_path / 'agy.json'
    _write_json(path, payload)
    monkeypatch.setenv('AGY_BRIDGE_DYNAMIC_CONFIG_PATH', str(path))
    return path


def test_default_is_false_without_file_or_env() -> None:
    assert agy_resume_enabled() is False


def test_home_default_path_is_read_without_cache(tmp_path: Path) -> None:
    path = tmp_path / '.dsh' / 'bridges' / 'agy-bridge' / 'dynamic_config.json'
    _write_json(path, _flag_payload(False))
    assert agy_resume_enabled() is False
    _write_json(path, _flag_payload(True))
    assert agy_resume_enabled() is True
    _write_json(path, _flag_payload(False))
    assert agy_resume_enabled() is False


@pytest.mark.parametrize('env_value', ['true', '1'])
def test_explicit_json_false_overrides_env_true(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env_value: str
) -> None:
    _use_agy_file(monkeypatch, tmp_path, _flag_payload(False))
    monkeypatch.setenv(AGY_RESUME_FLAG, env_value)
    assert agy_resume_enabled() is False


def test_file_changes_are_visible_in_same_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = _use_agy_file(monkeypatch, tmp_path, _flag_payload(False))
    assert agy_resume_enabled() is False
    _write_json(path, _flag_payload(True))
    assert agy_resume_enabled() is True
    _write_json(path, _flag_payload(False))
    assert agy_resume_enabled() is False


@pytest.mark.parametrize('raw', ['{broken', '[]', 'null', 'true', '42'])
def test_invalid_or_non_object_agy_json_fails_closed_without_hub_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str
) -> None:
    agy_path = tmp_path / 'invalid-agy.json'
    agy_path.write_text(raw, encoding='utf-8')
    monkeypatch.setenv('AGY_BRIDGE_DYNAMIC_CONFIG_PATH', str(agy_path))
    hub_path = tmp_path / 'hub.json'
    _write_json(hub_path, _flag_payload(True))
    monkeypatch.setenv('BRIDGE_DYNAMIC_CONFIG_PATH', str(hub_path))
    monkeypatch.setenv(AGY_RESUME_FLAG, 'true')
    assert agy_resume_enabled() is False


def test_missing_key_does_not_fall_back_to_hub_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_agy_file(monkeypatch, tmp_path, {})
    hub_path = tmp_path / 'hub.json'
    _write_json(hub_path, _flag_payload(True))
    monkeypatch.setenv('BRIDGE_DYNAMIC_CONFIG_PATH', str(hub_path))
    assert agy_resume_enabled() is False


def test_explicit_agy_file_takes_precedence_over_home_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home_path = tmp_path / '.dsh' / 'bridges' / 'agy-bridge' / 'dynamic_config.json'
    _write_json(home_path, _flag_payload(True))
    _use_agy_file(monkeypatch, tmp_path, _flag_payload(False))
    assert agy_resume_enabled() is False
