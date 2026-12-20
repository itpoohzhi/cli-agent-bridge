"""Красные регрессионные тесты резолвера флагов AGY dynamic_config (AD-001, AD-003)."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from core import agy_flag_config as flags, stream_resilience_runtime as srr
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


def _write_json(path: Path, payload: Mapping[str, object]) -> Path:
    path.write_text(json.dumps(dict(payload)), encoding="utf-8")
    return path


def _make_spy_reader(seen: list[Path]) -> Callable[[Path], Mapping[str, object]]:
    def _read(path: Path) -> Mapping[str, object]:
        seen.append(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("snapshot must be a JSON object")
        return data

    return _read


@pytest.mark.parametrize("value", [True, False])
def test_agy_overrides_hub(tmp_path: Path, value: bool) -> None:
    agy_path, hub_path = tmp_path / "agy.json", tmp_path / "hub.json"
    _write_json(agy_path, {CAP_CUTOFF_FLAG: value})
    _write_json(hub_path, {CAP_CUTOFF_FLAG: not value})
    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path), HUB_CONFIG_ENV: str(hub_path)}
    assert select_agy_config_path(env) == (str(agy_path), "agy_dynamic_config")
    seen: list[Path] = []
    res = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env, reader=_make_spy_reader(seen))
    assert isinstance(res, AgyFlagResolution) and res.value is value
    assert res.source == "agy_dynamic_config" and res.selected_path == str(agy_path)
    assert res.diagnostic is None and seen == [agy_path]


@pytest.mark.parametrize("env_raw", ["true", "1"])
def test_explicit_json_false_beats_truthy_env(env_raw: str, tmp_path: Path) -> None:
    agy_path = tmp_path / "agy.json"
    _write_json(agy_path, {CAP_CUTOFF_FLAG: False})
    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path), CAP_CUTOFF_FLAG: env_raw}
    pure = resolve_agy_bool_flag(
        CAP_CUTOFF_FLAG,
        default=True,
        env=env,
        snapshot={CAP_CUTOFF_FLAG: False},
        origin=AgyConfigOrigin(
            selected_path=str(agy_path), path_source="agy_dynamic_config"
        ),
    )
    loaded = load_agy_bool_flag(CAP_CUTOFF_FLAG, default=True, env=env)
    for res in (pure, loaded):
        assert res.value is False
        assert res.source == "agy_dynamic_config"
        assert res.selected_path == str(agy_path)


@pytest.mark.parametrize("override", [False, True])
def test_missing_key_never_reads_hub(tmp_path: Path, override: bool) -> None:
    agy, hub = tmp_path / "agy.json", tmp_path / "hub.json"
    _write_json(agy, {"OTHER_FLAG": True})
    _write_json(hub, {CAP_CUTOFF_FLAG: True})
    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy), HUB_CONFIG_ENV: str(hub)}
    if override:
        env[CAP_CUTOFF_FLAG] = "true"
    seen: list[Path] = []
    res = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env, reader=_make_spy_reader(seen))
    assert res.value is override and res.source == ("env" if override else "default")
    assert seen == [agy]


@pytest.mark.parametrize("agy_raw", [None, "", "   ", "\t\n"])
@pytest.mark.parametrize("with_default", [False, True])
def test_agy_isolation_and_explicit_legacy(
    agy_raw: str | None,
    with_default: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    progressive = "BRIDGE_AGY_PROGRESSIVE_COMMIT_ENABLED"
    retry = "BRIDGE_STREAM_MIDSTREAM_RETRY_ENABLED"
    hub = tmp_path / "hub.json"
    _write_json(hub, {progressive: True, retry: True, CAP_CUTOFF_FLAG: True})
    env = {HUB_CONFIG_ENV: str(hub)}
    if agy_raw is not None:
        env[AGY_DYNAMIC_CONFIG_ENV] = agy_raw
    default = tmp_path / ".dsh/bridges/agy-bridge/dynamic_config.json"
    if with_default:
        default.parent.mkdir(parents=True)
        _write_json(default, {progressive: False, retry: False, CAP_CUTOFF_FLAG: True})
        env["HOME"] = str(tmp_path)
    expected = (str(default), "agy_default_config") if with_default else (None, "none")
    assert select_agy_config_path(env) == expected
    legacy = select_agy_config_path(env, allow_legacy_hub=True)
    assert legacy == (expected if with_default else (str(hub), "legacy_dynamic_config"))
    seen: list[Path] = []
    reader = _make_spy_reader(seen)
    original = flags._load_snapshot_mapping
    monkeypatch.setattr(
        flags, "_load_snapshot_mapping", lambda p, r: original(p, reader)
    )
    monkeypatch.setattr(srr.cfg, "read_config_snapshot", lambda p: reader(Path(p)))
    assert not load_agy_bool_flag(progressive, env=env).value
    config = srr.StreamResilienceConfig.from_env(env, agy_scoped=True)
    assert not config.midstream_retry_enabled
    assert not config.flag_enabled("midstream_retry_enabled")
    turn = load_agy_turn_flags(default_path=default if with_default else None, env=env)
    assert turn == AgyTurnConfigSnapshot(64, with_default, False, False)
    assert seen == ([default] * 4 if with_default else [])
    hub_config = srr.StreamResilienceConfig.from_env(env)
    assert hub_config.midstream_retry_enabled
    assert hub_config.flag_enabled("midstream_retry_enabled")
    assert seen[-2:] == [hub, hub]


@pytest.mark.parametrize("blank", ["", "  "])
def test_both_config_paths_empty_uses_env_then_default(blank: str) -> None:
    empty_env = {AGY_DYNAMIC_CONFIG_ENV: blank, HUB_CONFIG_ENV: blank}
    assert select_agy_config_path(empty_env) == (None, "none")
    res_default = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=empty_env)
    assert res_default.value is False and res_default.source == "default"
    assert res_default.selected_path is None
    res_env = load_agy_bool_flag(
        CAP_CUTOFF_FLAG, env={**empty_env, CAP_CUTOFF_FLAG: "1"}
    )
    assert res_env.value is True and res_env.source == "env"
    assert res_env.selected_path is None


def test_corrupt_agy_json_fails_safe_without_hub_fallback(tmp_path: Path) -> None:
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
    assert res.value is False and res.source == "corrupt_fallback"
    assert res.selected_path == str(agy_path)
    assert isinstance(res.diagnostic, str) and bool(res.diagnostic.strip())


@pytest.mark.parametrize(
    "exc", [OSError("disk read error"), ValueError("bad json"), TypeError("not dict")]
)
def test_reader_errors_fail_safe_without_switching_to_hub(
    exc: Exception, tmp_path: Path
) -> None:
    agy_path = tmp_path / "agy.json"
    hub_path = tmp_path / "hub.json"
    _write_json(hub_path, {CAP_CUTOFF_FLAG: True})
    seen: list[Path] = []

    def _failing_reader(path: Path) -> Mapping[str, object]:
        seen.append(path)
        raise exc

    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path), HUB_CONFIG_ENV: str(hub_path)}
    res = load_agy_bool_flag(CAP_CUTOFF_FLAG, env=env, reader=_failing_reader)
    assert res.value is False and res.source == "corrupt_fallback"
    assert res.selected_path == str(agy_path)
    assert res.diagnostic is not None and str(exc) in res.diagnostic
    assert seen == [agy_path]


def test_atomic_replace_reloads_next_turn_without_mutating_captured_snapshot(
    tmp_path: Path,
) -> None:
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
    deep = tmp_path / "deep.json"
    deep.write_text("[" * 60000 + "]" * 60000, encoding="utf-8")
    bad_u = "~nonexistent_user_xyz_999/config.json"
    for bad, err in ((bad_u, "RuntimeError"), (str(deep), "RecursionError")):
        env = {AGY_DYNAMIC_CONFIG_ENV: bad, CAP_CUTOFF_FLAG: "1"}
        if err == "RecursionError":
            # deep.json (120000 Б) больше дефолтного size-cap 65536:
            # явный opt-in лимит, чтобы RecursionError по-прежнему достигал json.load.
            env["AGY_DYNAMIC_CONFIG_MAX_BYTES"] = "262144"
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


def test_resilience_config_agy_vs_hub(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    m, fe = (
        "midstream_retry_enabled",
        lambda e: srr.StreamResilienceConfig.from_env(e, agy_scoped=True),
    )
    ek = "BRIDGE_STREAM_MIDSTREAM_RETRY_ENABLED"
    a1 = _write_json(tmp_path / "a1.json", {m: True, "idle_timeout_s": 111.0})
    h1 = _write_json(tmp_path / "h1.json", {m: False, "idle_timeout_s": 222.0})
    c = fe(env := {AGY_DYNAMIC_CONFIG_ENV: str(a1), HUB_CONFIG_ENV: str(h1)})
    assert c.midstream_retry_enabled and c.idle_timeout_s == 111.0 and c.flag_enabled(m)
    ov, broken = srr.read_passthrough_timeout_overrides(env)
    assert not broken and ov["BRIDGE_IDLE_TIMEOUT_S"] == "222.0"
    a2, h2 = (
        _write_json(tmp_path / "a2.json", {m: False}),
        _write_json(tmp_path / "h2.json", {m: True}),
    )
    c2 = fe({AGY_DYNAMIC_CONFIG_ENV: str(a2), HUB_CONFIG_ENV: str(h2)})
    assert not c2.midstream_retry_enabled and not c2.flag_enabled(m)
    for k, v in (
        (ek, "false"),
        (AGY_DYNAMIC_CONFIG_ENV, str(a1)),
        (HUB_CONFIG_ENV, str(h2)),
    ):
        monkeypatch.setenv(k, v)
    ce, c0, d = fe({ek: "true"}), fe({}), srr.StreamResilienceConfig()
    assert ce.midstream_retry_enabled and ce.flag_enabled(m)
    assert not c0.midstream_retry_enabled and not c0.flag_enabled(m)
    assert c0.idle_timeout_s == ce.idle_timeout_s == d.idle_timeout_s
