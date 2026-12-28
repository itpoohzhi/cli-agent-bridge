"""L2 тесты ёмкости Scale Card и O(1) счётчиков телеметрии (GRAFT-01/GRAFT-03)."""

from __future__ import annotations

import pytest

from core.exec_loop_transport import (
    CliSlotGate,
    CliTransportBusyError,
    CliTransportPolicy,
)
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_telemetry import COUNTER_NAMES, ExecProfileTelemetry
from core.exec_profile_types import ExecPolicyInput, ExecRequest


def test_cli_slot_gate_saturation_and_rss_watermark() -> None:
    """Превышение лимита слотов (20+1) и порога RSS (512 MB+1) даёт busy_503 без спавна."""
    telemetry = ExecProfileTelemetry()
    gate = CliSlotGate(on_busy=lambda: telemetry.inc("busy_503"))
    policy = CliTransportPolicy(max_slots=20, rss_watermark_bytes=512 * 1024 * 1024)
    contexts = [gate.acquire("agy-stream-json", policy) for _ in range(20)]
    for ctx in contexts:
        ctx.__enter__()
    try:
        assert gate.active_count("agy-stream-json") == 20
        with pytest.raises(CliTransportBusyError, match="cli_coder_slots_busy"):
            with gate.acquire("agy-stream-json", policy):
                pass
    finally:
        for ctx in reversed(contexts):
            ctx.__exit__(None, None, None)
    assert gate.active_count("agy-stream-json") == 0
    assert telemetry.snapshot()["busy_503"] == 1

    rss_gate = CliSlotGate(
        rss_reader=lambda: 512 * 1024 * 1024 + 1,
        on_busy=lambda: telemetry.inc("busy_503"),
    )
    with pytest.raises(CliTransportBusyError, match="cli_rss_watermark_exceeded"):
        with rss_gate.acquire("agy-stream-json", policy):
            pass
    assert telemetry.snapshot()["busy_503"] == 2


def test_telemetry_counters_o1_and_no_dynamic_keys() -> None:
    """Телеметрия хранит только фиксированный набор O(1) счётчиков."""
    telemetry = ExecProfileTelemetry()
    assert set(telemetry.snapshot()) == set(COUNTER_NAMES)
    telemetry.inc("possible_effect")
    telemetry.inc("unclosed_tool_call", 2)
    snap = telemetry.snapshot()
    assert snap["possible_effect"] == 1
    assert snap["unclosed_tool_call"] == 2
    with pytest.raises(ValueError, match="unknown_telemetry_counter"):
        telemetry.inc("bearer_token")
    telemetry.reset()
    assert all(v == 0 for v in telemetry.snapshot().values())


def test_non_coder_legacy_path_zero_overhead() -> None:
    """Запрос без X-Exec-Profile сразу возвращает legacy-план без проверок."""
    decision = resolve_exec_plan(
        ExecPolicyInput(
            request=ExecRequest(requested_profile=None),
            feature_enabled=False, snapshot_valid=False, config_generation=0,
            principal_id=None, grant=None, capabilities=None, cwd_facts=None,
        )
    )
    assert decision.allowed and decision.plan is not None
    assert decision.plan.execution_mode == "legacy"
    assert decision.plan.execution_owner == "LEGACY"
