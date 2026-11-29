"""Wiring AD-009 (W2-E): `flags_snapshot`, `git_head_sha` в `/health` и строка `turn-resolved` в логе."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
from resilience_wiring_support import (
    FLAG_ENVS,
    REPO,
    collect_log,
    enable,
    facade,
    load_server,
    use_config,
)

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "bridges" / "agy-bridge") not in sys.path:
    sys.path.append(str(REPO / "bridges" / "agy-bridge"))

from agy_runtime import lossless_failure_bridge  # noqa: E402
from core.lossless_ack_policy import ENV_ACK_SLIDING_ENABLED  # noqa: E402
from core.lossless_delivery_policy import (  # noqa: E402
    ENV_CHUNK_ACK_TIMEOUT_S,
    ENV_FINAL_TURN_IDLE_TIMEOUT_S,
)

SIX_ENVS = frozenset(FLAG_ENVS.values())


@pytest.fixture(autouse=True)
def _isolate_bridge_key(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setenv("AGY_BRIDGE_KEY", "test-isolated-bridge-placeholder")


def test_runtime_fields_expose_default_off_snapshot_and_git_sha(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _ = use_config(monkeypatch, tmp_path)
    fields = load_server()._runtime_build_fields()  # pyright: ignore[reportPrivateUsage, reportAny]
    snapshot = fields["flags_snapshot"]
    assert set(snapshot) == SIX_ENVS and not any(snapshot.values())
    assert fields["resilience_flags"] == snapshot
    assert re.fullmatch(r"[0-9a-f]{40}", str(fields["git_head_sha"])), fields[
        "git_head_sha"
    ]
    assert (
        "boot_ts" in fields and "agy_binary_sha256" in fields
    )  # прежние поля не потеряны


def test_snapshot_follows_flags_without_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = load_server()
    enable(monkeypatch, tmp_path, "recovery", "mask")
    on = server._runtime_build_fields()["flags_snapshot"]  # pyright: ignore[reportPrivateUsage, reportAny]
    assert {k for k, v in on.items() if v} == {FLAG_ENVS["recovery"], FLAG_ENVS["mask"]}
    _ = use_config(monkeypatch, tmp_path)
    assert not any(server._runtime_build_fields()["flags_snapshot"].values())  # pyright: ignore[reportPrivateUsage, reportAny]


def test_health_last_turn_resolved_line_lists_enabled_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    enable(monkeypatch, tmp_path, "pause")
    line = str(facade().health_fields()["last_turn_resolved"])
    assert (
        line.startswith("turn-resolved reason=idle")
        and "flags_on=retry_window_pause" in line
    )


def test_turn_resolved_logged_only_when_a_flag_is_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _ = use_config(monkeypatch, tmp_path)
    lines, log = collect_log()
    facade()._say(log, "retry_gate:retry_allowed", 1)  # pyright: ignore[reportPrivateUsage]
    assert lines == []  # все флаги выкл.: логи побайтно как в базе
    enable(monkeypatch, tmp_path, "pause")
    facade()._say(log, "retry_gate:retry_allowed", 1)  # pyright: ignore[reportPrivateUsage]
    assert (
        len(lines) == 1 and "turn-resolved reason=retry.gate:retry.allowed" in lines[0]
    )
    assert "\n" not in lines[0] and "attempts=1" in lines[0]


def test_broken_config_fails_closed_in_health(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _ = use_config(monkeypatch, tmp_path, "{не json")
    monkeypatch.setenv(FLAG_ENVS["recovery"], "true")
    assert not any(load_server()._runtime_build_fields()["flags_snapshot"].values())  # pyright: ignore[reportPrivateUsage, reportAny]


def _timeouts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cfg_text: str
) -> dict[str, object]:
    """`lossless_timeouts` из `_runtime_build_fields()` при изолированном dynamic_config (module-константа)."""
    server = load_server()
    cfg = tmp_path / "dynamic_config.json"
    _ = cfg.write_text(cfg_text, encoding="utf-8")
    monkeypatch.setattr(server, "DYNAMIC_CONFIG_PATH", cfg)
    for env in (
        ENV_CHUNK_ACK_TIMEOUT_S,
        ENV_FINAL_TURN_IDLE_TIMEOUT_S,
        ENV_ACK_SLIDING_ENABLED,
    ):
        monkeypatch.delenv(env, raising=False)
    return server._runtime_build_fields()["lossless_timeouts"]  # pyright: ignore[reportPrivateUsage, reportAny]


def test_health_exposes_lossless_timeouts_snapshot_and_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    snap = _timeouts(monkeypatch, tmp_path, "{}")
    assert (
        snap["chunk_ack_timeout_s"] == 60.0
        and snap["chunk_ack_timeout_source"] == "default"
    )
    assert (
        snap["final_turn_idle_timeout_s"] == 180.0
        and snap["final_turn_idle_timeout_source"] == "default"
    )
    assert snap["chunk_ack_timeout_bounds_s"] == [1.0, 600.0]
    assert snap["final_turn_idle_timeout_bounds_s"] == [5.0, 1800.0]
    assert snap["ack_sliding_enabled"] is True and snap["ack_phase_ceiling_s"] == 600.0
    assert snap["resolution_order"] == ["env", "dynamic", "default"]

    dyn = _timeouts(
        monkeypatch,
        tmp_path,
        '{"lossless_chunk_ack_timeout_s": 120.0, "lossless_ack_sliding_enabled": false}',
    )
    assert (
        dyn["chunk_ack_timeout_s"] == 120.0
        and dyn["chunk_ack_timeout_source"] == "dynamic"
    )
    assert dyn["ack_sliding_enabled"] is False

    monkeypatch.setenv(
        ENV_CHUNK_ACK_TIMEOUT_S, "99999"
    )  # env бьёт dynamic; значение зажато границей
    env_snap = load_server()._runtime_build_fields()["lossless_timeouts"]  # pyright: ignore[reportPrivateUsage, reportAny]
    assert (
        env_snap["chunk_ack_timeout_s"] == 600.0
        and env_snap["chunk_ack_timeout_source"] == "env"
    )


def test_runtime_fields_keep_preexisting_keys_with_lossless_timeouts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _ = _timeouts(monkeypatch, tmp_path, "{}")
    fields = load_server()._runtime_build_fields()  # pyright: ignore[reportPrivateUsage, reportAny]
    for key in (
        "flags_snapshot",
        "resilience_flags",
        "git_head_sha",
        "boot_ts",
        "agy_binary_sha256",
        "agy_home",
        "lossless_timeouts",
    ):
        assert key in fields, key


def test_startup_log_emits_agy_lossless_timeouts_matching_health(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _ = _timeouts(monkeypatch, tmp_path, '{"lossless_final_turn_idle_timeout_s": 240}')
    cfg_path = load_server().DYNAMIC_CONFIG_PATH  # pyright: ignore[reportAny]
    lines, log = collect_log()
    _ = lossless_failure_bridge.log_startup_timeouts(cfg_path, log)
    assert (
        len(lines) == 1
        and lines[0].startswith("agy_lossless_timeouts ")
        and "\n" not in lines[0]
    )
    payload = json.loads(lines[0].removeprefix("agy_lossless_timeouts "))
    assert payload == load_server()._runtime_build_fields()["lossless_timeouts"]  # pyright: ignore[reportPrivateUsage, reportAny]
    assert (
        payload["final_turn_idle_timeout_s"] == 240.0
        and payload["final_turn_idle_timeout_source"] == "dynamic"
    )
    assert not re.search(
        r"(?i)key|token|secret|prompt", lines[0].replace("timeout", "")
    )
