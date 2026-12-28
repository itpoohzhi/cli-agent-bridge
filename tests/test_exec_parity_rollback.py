"""L2 тесты отката ON->OFF, PGID-изоляции 2 сессий и порядка тестов (GRAFT-04)."""

from __future__ import annotations

import json
from pathlib import Path
import signal

import pytest

from core.exec_loop_pgid import PgidCleanupRegistry, PgidEntry, PgidHooks
from core.exec_profile_capabilities import resolve_execution_owner, resolve_route_capabilities
from core.exec_profile_config import is_cli_server_loop_enabled, read_cli_server_loop_transports
from core.exec_profile_config import resolve_effective_cli_server_loop
from core.exec_profile_telemetry import ExecProfileTelemetry
from core.exec_profile_types import ExecConfigSnapshot


@pytest.mark.parametrize(
    "dyn_on,dyn_wl,snap_on,snap_wl,expected_on,expected_wl",
    [
        (True, ["agy-stream-json"], True, ("agy-stream-json",), True, ("agy-stream-json",)),
        (False, ["agy-stream-json"], True, ("agy-stream-json",), False, ()),
        (True, [], True, ("agy-stream-json",), False, ()),
        (True, ["agy-stream-json"], False, ("agy-stream-json",), False, ()),
        (True, ["agy-stream-json"], True, (), False, ()),
        (True, ["agy-stream-json", "msp-v1"], True, ("msp-v1", "opencode-acp"), True, ("msp-v1",)),
    ],
)
def test_cli_server_loop_and_composition_matrix(
    tmp_path: Path,
    dyn_on: bool,
    dyn_wl: list[str],
    snap_on: bool,
    snap_wl: tuple[str, ...],
    expected_on: bool,
    expected_wl: tuple[str, ...],
) -> None:
    """AND-композиция: отключение флага или сужение списка в любом источнике закрывает допуск."""
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text(
        json.dumps({"BRIDGE_EXEC_CLI_SERVER_LOOP_ENABLED": dyn_on, "exec_profile_cli_transports": dyn_wl}),
        encoding="utf-8",
    )
    snap = ExecConfigSnapshot(
        enabled=True, valid=True, generation=1, content_sha256="a" * 64,
        grants={}, sensitive_roots=(),
        cli_server_loop_enabled=snap_on, cli_server_loop_transports=snap_wl,
    )
    actual_on, actual_wl = resolve_effective_cli_server_loop(snap, {"BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg)})
    assert (actual_on, actual_wl) == (expected_on, expected_wl)


def test_env_cli_transports_intersects_with_dynamic_config_file(tmp_path: Path) -> None:
    """Пустой whitelist в dynamic_config.json блокирует допуск даже при заданном BRIDGE_EXEC_CLI_TRANSPORTS."""
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text(
        json.dumps({"BRIDGE_EXEC_CLI_SERVER_LOOP_ENABLED": True, "exec_profile_cli_transports": []}),
        encoding="utf-8",
    )
    snap = ExecConfigSnapshot(
        enabled=True, valid=True, generation=1, content_sha256="a" * 64,
        grants={}, sensitive_roots=(),
        cli_server_loop_enabled=True, cli_server_loop_transports=("agy-stream-json",),
    )
    env = {"BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg), "BRIDGE_EXEC_CLI_TRANSPORTS": "agy-stream-json"}
    assert resolve_effective_cli_server_loop(snap, env) == (False, ())


def test_on_to_off_rollback_blocks_new_cli_coder_leases(tmp_path: Path) -> None:
    """Откат флага ON->OFF мгновенно отключает CLI server-loop (0 новых аренд)."""
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text(
        json.dumps(
            {
                "BRIDGE_EXEC_CLI_SERVER_LOOP_ENABLED": True,
                "exec_profile_cli_transports": ["agy-stream-json"],
            }
        ),
        encoding="utf-8",
    )
    env = {"BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg)}
    caps_on = resolve_route_capabilities(
        "agy",
        "agy-stream-json",
        cli_server_loop_enabled=is_cli_server_loop_enabled(env),
        cli_server_loop_transports=read_cli_server_loop_transports(env),
    )
    assert caps_on is not None and resolve_execution_owner(caps_on) == "SERVER_LOOP"

    # Откат: выключаем флаг в dynamic_config.json
    cfg.write_text(
        json.dumps(
            {
                "BRIDGE_EXEC_CLI_SERVER_LOOP_ENABLED": False,
                "exec_profile_cli_transports": ["agy-stream-json"],
            }
        ),
        encoding="utf-8",
    )
    caps_off = resolve_route_capabilities(
        "agy",
        "agy-stream-json",
        cli_server_loop_enabled=is_cli_server_loop_enabled(env),
        cli_server_loop_transports=read_cli_server_loop_transports(env),
    )
    assert caps_off is not None
    assert not caps_off.supports_server_native
    assert resolve_execution_owner(caps_off) == "LEGACY"


@pytest.mark.parametrize("cancel_first", ["A", "B"])
def test_two_session_pgid_cancel_isolation(cancel_first: str) -> None:
    """Отмена одной сессии (в прямом и обратном порядке) не сигналит чужой PGID."""
    signals_sent: list[tuple[int, int]] = []
    reaped: list[int] = []
    alive: set[int] = {101, 202}
    telemetry = ExecProfileTelemetry()

    def _killpg(pgid: int, sig: int) -> None:
        signals_sent.append((pgid, sig))
        if sig == signal.SIGKILL:
            alive.discard(pgid)

    registry = PgidCleanupRegistry(
        PgidHooks(
            killpg_fn=_killpg,
            identity_fn=lambda pid: f"start-{pid}",
            alive_fn=lambda pid: pid in alive,
            reap_fn=lambda pid: reaped.append(pid),
            grace_s=0.0,
            on_foreign=lambda: telemetry.inc("foreign_pgid"),
        )
    )
    registry.register(PgidEntry("lease-A", 1, 101, 101, "start-101"))
    registry.register(PgidEntry("lease-B", 1, 202, 202, "start-202"))

    first_pgid = 101 if cancel_first == "A" else 202
    second_pgid = 202 if cancel_first == "A" else 101
    first_lease = f"lease-{cancel_first}"
    second_lease = "lease-B" if cancel_first == "A" else "lease-A"

    res1 = registry.terminate_owned(first_lease, 1)
    assert res1.terminated is True and res1.reaped is True
    assert second_pgid in alive
    assert all(pgid == first_pgid for pgid, _ in signals_sent)
    assert registry.active_count() == 1

    res2 = registry.terminate_owned(second_lease, 1)
    assert res2.terminated is True and res2.reaped is True
    assert registry.active_count() == 0
    assert sorted(reaped) == [101, 202]
    assert telemetry.snapshot()["foreign_pgid"] == 0


def test_pgid_registry_skips_foreign_start_identity() -> None:
    """Несовпадение start_identity запрещает посылку любого сигнала и увеличивает счётчик."""
    signals_sent: list[tuple[int, int]] = []
    telemetry = ExecProfileTelemetry()
    registry = PgidCleanupRegistry(
        PgidHooks(
            killpg_fn=lambda pgid, sig: signals_sent.append((pgid, sig)),
            identity_fn=lambda _: "reused-pid-identity",
            grace_s=0.0,
            on_foreign=lambda: telemetry.inc("foreign_pgid"),
        )
    )
    registry.register(PgidEntry("lease-X", 2, 555, 555, "original-identity"))
    res = registry.terminate_owned("lease-X", 2)
    assert res.terminated is False
    assert res.foreign_skipped is True
    assert signals_sent == []
    assert telemetry.snapshot()["foreign_pgid"] == 1
