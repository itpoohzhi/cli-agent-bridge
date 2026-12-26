"""Тесты снимка guard-флагов AGY: изоляция от hub, fail-closed, горячий путь."""

from __future__ import annotations

import builtins
import json
import os
import socket
import subprocess
import threading
import time
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from core.agy_tool_guard_flags import (
    AgyFlagSnapshotStore,
    AgyToolGuardFlags,
    format_agy_effective_flags,
)

_FIELDS: dict[str, str] = {
    "BRIDGE_TOOL_JSON_REPAIR_ENABLED": "repair_enabled",
    "BRIDGE_POST_CALL_CUTOFF_ENABLED": "post_call_cutoff_enabled",
    "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED": "cap_cutoff_enabled",
    "BRIDGE_AGY_POST_CALL_TAIL_SCAN_ENABLED": "tail_scan_enabled",
    "BRIDGE_AGY_ECHO_DEDUP_MODE": "echo_dedup_mode",
    "BRIDGE_AGY_EXACT_TOOL_RESULT_MODE": "exact_tool_result_mode",
    "BRIDGE_AGY_ENVELOPE_NORMALIZATION_ENABLED": "envelope_hoist_enabled",
    "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED": "envelope_conflict_guard_enabled",
}
_ON: dict[str, object] = {k: "active" if k.endswith("_MODE") else True for k in _FIELDS}
_OFF: dict[str, object] = {k: "off" if k.endswith("_MODE") else False for k in _FIELDS}
_SAFE: dict[str, object] = {**_OFF, "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED": True}
_THREAD_NAME = "agy-guard-flags"


def _write(path: Path, payload: object) -> Path:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    staged = path.with_suffix(".tmp")
    _ = staged.write_text(text, encoding="utf-8")
    os.replace(staged, path)
    return path


def _env(tmp_path: Path, agy: object, hub: object) -> dict[str, str]:
    return {
        "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(_write(tmp_path / "agy.json", agy)),
        "BRIDGE_DYNAMIC_CONFIG_PATH": str(_write(tmp_path / "hub.json", hub)),
    }


def _values(flags: AgyToolGuardFlags) -> dict[str, object]:
    return {key: getattr(flags, name) for key, name in _FIELDS.items()}


def _assert_fail_closed(flags: AgyToolGuardFlags) -> None:
    assert flags.corrupt is True
    assert _values(flags) == _SAFE
    assert dict(flags.sources) == dict.fromkeys(_FIELDS, "corrupt_fallback")


def _alive_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == _THREAD_NAME]


@pytest.mark.parametrize(("agy", "hub"), [(_ON, _OFF), (_OFF, _ON)])
def test_hub_config_never_shadows_agy(
    tmp_path: Path, agy: dict[str, object], hub: dict[str, object]
) -> None:
    flags = AgyFlagSnapshotStore(env=_env(tmp_path, agy, hub)).current()

    assert _values(flags) == agy
    assert dict(flags.sources) == dict.fromkeys(_FIELDS, "agy_dynamic_config")
    assert flags.selected_path == str(tmp_path / "agy.json")
    assert flags.corrupt is False


def test_hub_config_ignored_without_agy_config(tmp_path: Path) -> None:
    env = {"BRIDGE_DYNAMIC_CONFIG_PATH": str(_write(tmp_path / "hub.json", _ON))}

    flags = AgyFlagSnapshotStore(env=env).current()

    assert _values(flags) == _SAFE
    assert flags.selected_path is None
    assert dict(flags.sources) == dict.fromkeys(_FIELDS, "default")


@pytest.mark.parametrize(
    "broken",
    [
        "{not json",
        "",
        "[1, 2]",
        '"text"',
        {**_ON, "BRIDGE_AGY_ECHO_DEDUP_MODE": "strict"},
        {**_ON, "BRIDGE_AGY_EXACT_TOOL_RESULT_MODE": True},
        {**_ON, "BRIDGE_TOOL_JSON_REPAIR_ENABLED": "maybe"},
        {**_ON, "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED": None},
    ],
)
def test_corrupt_agy_config_fails_closed(tmp_path: Path, broken: object) -> None:
    env = _env(tmp_path, broken, _ON)
    env.update({key: "active" if key.endswith("_MODE") else "1" for key in _FIELDS})

    _assert_fail_closed(AgyFlagSnapshotStore(env=env).current())


@pytest.mark.parametrize("kind", ["missing", "symlink", "fifo", "directory", "oversize"])
def test_unreadable_agy_config_fails_closed(tmp_path: Path, kind: str) -> None:
    env = _env(tmp_path, _ON, _ON)
    target = tmp_path / "bad.json"
    if kind == "symlink":
        target.symlink_to(tmp_path / "agy.json")
    elif kind == "fifo":
        os.mkfifo(target)
    elif kind == "directory":
        target.mkdir()
    elif kind == "oversize":
        _ = _write(target, _ON)
        env["AGY_DYNAMIC_CONFIG_MAX_BYTES"] = "16"
    env["AGY_BRIDGE_DYNAMIC_CONFIG_PATH"] = str(target)

    _assert_fail_closed(AgyFlagSnapshotStore(env=env).current())


def test_env_applies_only_to_keys_absent_from_file(tmp_path: Path) -> None:
    env = _env(tmp_path, {"BRIDGE_AGY_ECHO_DEDUP_MODE": "shadow"}, _OFF)
    env["BRIDGE_AGY_ECHO_DEDUP_MODE"] = "active"
    env["BRIDGE_AGY_EXACT_TOOL_RESULT_MODE"] = " Active "
    env["BRIDGE_TOOL_JSON_REPAIR_ENABLED"] = "on"
    env["BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED"] = "garbage"

    flags = AgyFlagSnapshotStore(env=env).current()
    sources = dict(flags.sources)

    assert flags.echo_dedup_mode == "shadow"
    assert flags.exact_tool_result_mode == "active"
    assert flags.repair_enabled is True
    assert flags.envelope_conflict_guard_enabled is True
    assert sources["BRIDGE_AGY_EXACT_TOOL_RESULT_MODE"] == "env"
    assert sources["BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED"] == "default"
    assert flags.corrupt is False


def test_current_does_no_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = AgyFlagSnapshotStore(env=_env(tmp_path, _ON, _OFF))
    expected = store.current()
    calls: list[str] = []

    def _forbidden(*_args: object, **_kwargs: object) -> None:
        calls.append("io")
        raise AssertionError("I/O on hot path")

    with monkeypatch.context() as patch:
        for owner, name in (
            (builtins, "open"),
            (os, "open"),
            (os, "stat"),
            (socket, "socket"),
            (subprocess, "Popen"),
        ):
            patch.setattr(owner, name, _forbidden)
        same = all(store.current() is expected for _ in range(10_000))

    assert same
    assert calls == []


def test_snapshot_is_immutable_and_refresh_swaps_it(tmp_path: Path) -> None:
    env = _env(tmp_path, _ON, _OFF)
    store = AgyFlagSnapshotStore(env=env)
    before = store.current()
    with pytest.raises(FrozenInstanceError):
        setattr(before, "repair_enabled", False)

    _ = _write(tmp_path / "agy.json", _OFF)
    assert store.current() is before
    after = store.refresh()

    assert store.current() is after
    assert _values(before) == _ON
    assert _values(after) == _OFF


def _wait_for(store: AgyFlagSnapshotStore, expected: dict[str, object]) -> bool:
    deadline = time.monotonic() + 5.0
    pause = threading.Event()
    while time.monotonic() < deadline:
        if _values(store.current()) == expected:
            return True
        _ = pause.wait(0.01)
    return False


def test_background_thread_reloads_and_stops(tmp_path: Path) -> None:
    env = _env(tmp_path, _ON, _OFF)
    env["AGY_FLAG_CACHE_TTL_S"] = "0.01"
    store = AgyFlagSnapshotStore(env=env)
    try:
        store.start()
        store.start()
        assert [t.daemon for t in _alive_threads()] == [True]
        _ = _write(tmp_path / "agy.json", _OFF)
        assert _wait_for(store, _OFF)
        _ = _write(tmp_path / "agy.json", "{broken")
        assert _wait_for(store, _SAFE)
        _ = _write(tmp_path / "agy.json", _ON)
        assert _wait_for(store, _ON)
    finally:
        store.stop()

    assert _alive_threads() == []


@pytest.mark.parametrize("ttl", ["3600", "inf"])
def test_stop_interrupts_long_wait_and_allows_restart(tmp_path: Path, ttl: str) -> None:
    env = _env(tmp_path, _ON, _OFF)
    env["AGY_FLAG_CACHE_TTL_S"] = ttl
    store = AgyFlagSnapshotStore(env=env)
    store.stop()
    for _ in range(2):
        store.start()
        assert len(_alive_threads()) == 1
        store.stop(timeout_s=2.0)
        assert _alive_threads() == []


@pytest.mark.parametrize("agy", [_ON, "{broken"])
def test_format_lists_all_flags_without_foreign_values(tmp_path: Path, agy: object) -> None:
    env = _env(tmp_path, agy, _OFF)
    env["SOME_API_TOKEN"] = "secret-value"
    flags = AgyFlagSnapshotStore(env=env).current()

    text = format_agy_effective_flags(flags)
    effective = json.loads(text)["agy_effective_flags"]

    assert set(effective) == set(_FIELDS)
    assert {k: v["value"] for k, v in effective.items()} == _values(flags)
    assert {k: v["source"] for k, v in effective.items()} == dict(flags.sources)
    assert "secret-value" not in text
