"""Красные регрессионные тесты резолвера флагов AGY dynamic_config (AD-001, AD-003)."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from core.agy_dynamic_config_path import AGY_DYNAMIC_CONFIG_ENV
from core.agy_flag_config import (
    AgyConfigOrigin,
    AgyFlagResolution,
    AgyTurnConfigSnapshot,
    load_agy_bool_flag,
    load_agy_turn_flags,
    read_agy_max_tool_calls_from_env,
    resolve_agy_bool_flag,
    select_agy_config_path,
)

HUB_CONFIG_ENV = "BRIDGE_DYNAMIC_CONFIG_PATH"
CAP_CUTOFF_FLAG = "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED"


def _write_json(path: Path, payload: Mapping[str, object]) -> None:
    """Записать JSON-словарь в указанный файл конфигурации."""
    path.write_text(json.dumps(dict(payload)), encoding="utf-8")


def _make_spy_reader(seen: list[Path]) -> Callable[[Path], Mapping[str, object]]:
    """Создать reader-шпион, фиксирующий каждый открытый путь."""

    def _read(path: Path) -> Mapping[str, object]:
        seen.append(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("snapshot must be a JSON object")
        return data

    return _read


def test_agy_true_overrides_hub_false(tmp_path: Path) -> None:
    """Конфликт AGY=true и hub=false: побеждает AGY dynamic_config."""
    agy_path = tmp_path / "agy.json"
    hub_path = tmp_path / "hub.json"
    _write_json(agy_path, {CAP_CUTOFF_FLAG: True})
    _write_json(hub_path, {CAP_CUTOFF_FLAG: False})
    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path), HUB_CONFIG_ENV: str(hub_path)}

    selected, path_source = select_agy_config_path(env)
    assert (selected, path_source) == (str(agy_path), "agy_dynamic_config")

    res = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env)
    assert isinstance(res, AgyFlagResolution)
    assert res.value is True
    assert res.source == "agy_dynamic_config"
    assert res.selected_path == str(agy_path)
    assert res.diagnostic is None


def test_agy_false_overrides_hub_true_without_reading_hub(tmp_path: Path) -> None:
    """Конфликт AGY=false и hub=true: побеждает AGY, hub не читается."""
    agy_path = tmp_path / "agy.json"
    hub_path = tmp_path / "hub.json"
    _write_json(agy_path, {CAP_CUTOFF_FLAG: False})
    _write_json(hub_path, {CAP_CUTOFF_FLAG: True})
    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path), HUB_CONFIG_ENV: str(hub_path)}
    seen: list[Path] = []

    res = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env, reader=_make_spy_reader(seen))
    assert res.value is False
    assert res.source == "agy_dynamic_config"
    assert res.selected_path == str(agy_path)
    assert seen == [agy_path]


@pytest.mark.parametrize("env_raw", ["true", "1"])
def test_explicit_json_false_beats_truthy_env(env_raw: str, tmp_path: Path) -> None:
    """Явный JSON false имеет приоритет над env='true' и env='1'."""
    agy_path = tmp_path / "agy.json"
    _write_json(agy_path, {CAP_CUTOFF_FLAG: False})
    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path), CAP_CUTOFF_FLAG: env_raw}

    pure = resolve_agy_bool_flag(
        CAP_CUTOFF_FLAG,
        default=True,
        env=env,
        snapshot={CAP_CUTOFF_FLAG: False},
        origin=AgyConfigOrigin(
            selected_path=str(agy_path),
            path_source="agy_dynamic_config",
        ),
    )
    loaded = load_agy_bool_flag(CAP_CUTOFF_FLAG, default=True, env=env)

    for res in (pure, loaded):
        assert res.value is False
        assert res.source == "agy_dynamic_config"
        assert res.selected_path == str(agy_path)


def test_missing_key_in_agy_snapshot_never_reads_hub(tmp_path: Path) -> None:
    """Отсутствие ключа в AGY snapshot ведёт в env -> default, но не в hub."""
    agy_path = tmp_path / "agy.json"
    hub_path = tmp_path / "hub.json"
    _write_json(agy_path, {"OTHER_FLAG": True})
    _write_json(hub_path, {CAP_CUTOFF_FLAG: True})
    base_env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path), HUB_CONFIG_ENV: str(hub_path)}
    seen_default: list[Path] = []
    seen_env: list[Path] = []

    res_default = load_agy_bool_flag(
        CAP_CUTOFF_FLAG, env=base_env, reader=_make_spy_reader(seen_default)
    )
    assert res_default.value is False
    assert res_default.source == "default"
    assert seen_default == [agy_path]

    env_override = {**base_env, CAP_CUTOFF_FLAG: "true"}
    res_env = load_agy_bool_flag(
        CAP_CUTOFF_FLAG, env=env_override, reader=_make_spy_reader(seen_env)
    )
    assert res_env.value is True
    assert res_env.source == "env"
    assert seen_env == [agy_path]


@pytest.mark.parametrize("agy_raw", [None, "", "   ", "\t\n"])
def test_empty_or_missing_agy_path_falls_back_to_legacy_hub(
    agy_raw: str | None, tmp_path: Path
) -> None:
    """Пустой или отсутствующий AGY-путь использует legacy BRIDGE_DYNAMIC_CONFIG_PATH."""
    hub_path = tmp_path / "hub.json"
    _write_json(hub_path, {CAP_CUTOFF_FLAG: True})
    env: dict[str, str] = {HUB_CONFIG_ENV: str(hub_path)}
    if agy_raw is not None:
        env[AGY_DYNAMIC_CONFIG_ENV] = agy_raw

    assert select_agy_config_path(env) == (str(hub_path), "legacy_dynamic_config")
    res = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env)
    assert res.value is True
    assert res.source == "legacy_dynamic_config"
    assert res.selected_path == str(hub_path)


@pytest.mark.parametrize("blank", ["", "  "])
def test_both_config_paths_empty_uses_env_then_default(blank: str) -> None:
    """Если оба пути пусты, работает приоритет env -> default без чтения файлов."""
    empty_env = {AGY_DYNAMIC_CONFIG_ENV: blank, HUB_CONFIG_ENV: blank}
    assert select_agy_config_path(empty_env) == (None, "none")

    res_default = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=empty_env)
    assert res_default.value is False
    assert res_default.source == "default"
    assert res_default.selected_path is None

    res_env = load_agy_bool_flag(
        CAP_CUTOFF_FLAG, env={**empty_env, CAP_CUTOFF_FLAG: "1"}
    )
    assert res_env.value is True
    assert res_env.source == "env"
    assert res_env.selected_path is None


def test_corrupt_agy_json_fails_safe_without_hub_fallback(tmp_path: Path) -> None:
    """Битый JSON в AGY-файле не откатывается на hub и возвращает corrupt_fallback."""
    agy_path = tmp_path / "agy.json"
    hub_path = tmp_path / "hub.json"
    agy_path.write_text("{corrupt json", encoding="utf-8")
    _write_json(hub_path, {CAP_CUTOFF_FLAG: True})
    env = {
        AGY_DYNAMIC_CONFIG_ENV: str(agy_path),
        HUB_CONFIG_ENV: str(hub_path),
        CAP_CUTOFF_FLAG: "true",
    }

    res = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env)
    assert res.value is False
    assert res.source == "corrupt_fallback"
    assert res.selected_path == str(agy_path)
    assert isinstance(res.diagnostic, str) and bool(res.diagnostic.strip())


@pytest.mark.parametrize(
    "exc",
    [OSError("disk read error"), ValueError("bad json"), TypeError("not dict")],
)
def test_reader_errors_fail_safe_without_switching_to_hub(
    exc: Exception, tmp_path: Path
) -> None:
    """Ошибки чтения OSError/ValueError/TypeError дают corrupt_fallback без hub."""
    agy_path = tmp_path / "agy.json"
    hub_path = tmp_path / "hub.json"
    _write_json(hub_path, {CAP_CUTOFF_FLAG: True})
    seen: list[Path] = []

    def _failing_reader(path: Path) -> Mapping[str, object]:
        seen.append(path)
        raise exc

    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path), HUB_CONFIG_ENV: str(hub_path)}
    res = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env, reader=_failing_reader)
    assert res.value is False
    assert res.source == "corrupt_fallback"
    assert res.selected_path == str(agy_path)
    assert res.diagnostic is not None and str(exc) in res.diagnostic
    assert seen == [agy_path]


def test_atomic_replace_reloads_next_turn_without_mutating_captured_snapshot(
    tmp_path: Path,
) -> None:
    """Атомарный os.replace (true -> false) действует на новом ходе без рестарта."""
    agy_path = tmp_path / "agy.json"
    staged_path = tmp_path / "agy.json.tmp"
    _write_json(agy_path, {CAP_CUTOFF_FLAG: True})
    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path)}

    turn1 = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env)
    assert turn1.value is True
    assert turn1.source == "agy_dynamic_config"
    assert not hasattr(turn1, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        turn1.value = False  # type: ignore[misc]

    _write_json(staged_path, {CAP_CUTOFF_FLAG: False})
    os.replace(staged_path, agy_path)

    assert turn1.value is True
    turn2 = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env)
    assert turn2.value is False
    assert turn2.source == "agy_dynamic_config"


def test_cap_cutoff_code_default_is_false() -> None:
    """Кодовый default для BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED строго равен False."""
    pure = resolve_agy_bool_flag(CAP_CUTOFF_FLAG, env={})
    loaded = load_agy_bool_flag(CAP_CUTOFF_FLAG, env={})

    for res in (pure, loaded):
        assert res.value is False
        assert res.source == "default"
        assert res.selected_path is None
        assert res.diagnostic is None


def test_runtime_and_recursion_errors_fail_safe_and_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """RuntimeError/RecursionError: fail-safe и warning; валидный false — тихо."""
    deep = tmp_path / "deep.json"
    deep.write_text("[" * 60000 + "]" * 60000, encoding="utf-8")
    bad_u = "~nonexistent_user_xyz_999/config.json"
    for bad, err in ((bad_u, "RuntimeError"), (str(deep), "RecursionError")):
        env = {AGY_DYNAMIC_CONFIG_ENV: bad, CAP_CUTOFF_FLAG: "1"}
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="core.agy_flag_config"):
            res = load_agy_bool_flag(CAP_CUTOFF_FLAG, default=True, env=env)
            max_c = read_agy_max_tool_calls_from_env(env, default=32)
            turn = load_agy_turn_flags(env=env, default_max_calls=32)
        assert not res.value and res.source == "corrupt_fallback"
        assert res.diagnostic is not None and err in res.diagnostic
        assert max_c == 32 and turn == AgyTurnConfigSnapshot(32, False, False, False)
        assert len(caplog.records) == 3
        assert all(err in r.getMessage() for r in caplog.records)
    _write_json(ok := tmp_path / "ok.json", {CAP_CUTOFF_FLAG: False})
    ok_env = {AGY_DYNAMIC_CONFIG_ENV: str(ok)}
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.agy_flag_config"):
        assert not load_agy_bool_flag(CAP_CUTOFF_FLAG, env=ok_env).value
        assert read_agy_max_tool_calls_from_env(ok_env, default=32) == 32
        assert not load_agy_turn_flags(env=ok_env).cap_cutoff_enabled
    assert caplog.records == []


def test_load_agy_turn_flags_single_read_and_ignores_hub(tmp_path: Path) -> None:
    """load_agy_turn_flags читает AGY-файл один раз за ход и игнорирует hub."""
    data = {
        "AGY_MAX_TOOL_CALLS": 128,
        CAP_CUTOFF_FLAG: True,
        "BRIDGE_POST_CALL_CUTOFF_ENABLED": True,
        "BRIDGE_TOOL_JSON_REPAIR_ENABLED": True,
    }
    _write_json(agy := tmp_path / "agy.json", data)
    _write_json(hub := tmp_path / "hub.json", data)
    seen: list[Path] = []
    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy)}
    snap = load_agy_turn_flags(env=env, reader=_make_spy_reader(seen))
    assert seen == [agy] and snap == AgyTurnConfigSnapshot(128, True, True, True)
    seen_h: list[Path] = []
    h_env = {HUB_CONFIG_ENV: str(hub)}
    h_snap = load_agy_turn_flags(None, env=h_env, reader=_make_spy_reader(seen_h))
    assert seen_h == [] and h_snap == AgyTurnConfigSnapshot(64, False, False, False)
