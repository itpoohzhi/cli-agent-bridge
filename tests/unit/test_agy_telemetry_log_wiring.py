from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapters.agy_live_bridge import log_effective_policy_if_enabled, log_turn_outcome_correlation
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_session import PoolFrame
from adapters.stdio_drivers.agy_resident_turn import log_frame_decision
from adapters.stdio_drivers.agy_stream_driver import PoolDeps, ResidentAgyPool
from core.agy_resident_home import PoolPolicy, ResidentHomeStore
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext
from core.lossless_contracts import MIN_FRAME_BYTES
from core.telemetry_log_wiring import RESIDENT_INFO_LOGGERS, configure_resident_info_loggers


EXPECTED_LOGGERS = {
    "adapters.agy_runtime",
    "adapters.agy_turn_resume",
    "adapters.stdio_drivers.agy_pool_eligibility",
    "adapters.stdio_drivers.agy_pool_session",
    "adapters.stdio_drivers.agy_stream_driver",
    "adapters.agy_live_bridge",
    "core.turn_phase_span",
    "core.stdio_resident.codex_commentary_policy",
    "core.agy_prompt_tool_compactor",
    "core.tool_emulation",
}


@pytest.fixture
def sink(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    messages: list[str] = []
    loggers = [logging.getLogger(name) for name in EXPECTED_LOGGERS.union(RESIDENT_INFO_LOGGERS)]
    levels = {logger: logger.level for logger in loggers}
    try:
        for logger in loggers:
            monkeypatch.setattr(logger, "handlers", [])
            monkeypatch.setattr(logger, "propagate", True)
            monkeypatch.setattr(logger, "disabled", False)
            logger.setLevel(logging.WARNING)
        configure_resident_info_loggers(messages.append)
        yield messages
    finally:
        for logger, level in levels.items():
            logger.setLevel(level)
            for handler in logger.handlers:
                handler.close()


@pytest.mark.parametrize("level", [logging.INFO, logging.WARNING])
def test_resident_info_loggers_includes_all_four_and_wires_idempotently(
    sink: list[str], level: int,
) -> None:
    assert set(RESIDENT_INFO_LOGGERS) == EXPECTED_LOGGERS
    assert len(RESIDENT_INFO_LOGGERS) == len(EXPECTED_LOGGERS)
    loggers = configure_resident_info_loggers(sink.append)
    assert tuple(logger.name for logger in loggers) == RESIDENT_INFO_LOGGERS
    for logger in loggers:
        assert logger.propagate is False
        assert logger.level == logging.INFO
        logger.log(level, "%s", logger.name)
    assert sink == list(RESIDENT_INFO_LOGGERS)


@pytest.mark.parametrize("enabled", [True, False])
def test_frame_decision_and_live_bridge_events_reach_sink_only_when_diagnostics_enabled(
    sink: list[str], enabled: bool,
) -> None:
    policy = AgyTurnPolicy(diagnostics_enabled=enabled)
    frame = PoolFrame("frame_oversize", encoded_frame_bytes=MIN_FRAME_BYTES + 1)
    log_frame_decision(
        frame,
        "fallback",
        PoolPolicy(frame_clamp_bytes=MIN_FRAME_BYTES),
        policy,
        logging.getLogger("adapters.stdio_drivers.agy_stream_driver"),
    )
    log_effective_policy_if_enabled(policy)
    log_turn_outcome_correlation(policy, req_id="req-7", lane="cold", outcome="completed")
    if not enabled:
        assert sink == []
        return
    assert [message.partition(" ")[0] for message in sink] == [
        "agy_resident_frame_decision", "agy_effective_policy", "agy_turn_outcome_correlation",
    ]
    assert "frame_oversize" in sink[0]
    assert "snapshot" in sink[1]
    assert "req_id=req-7 lane=cold outcome=completed" in sink[2]


@pytest.fixture
def pool(tmp_path: Path) -> ResidentAgyPool:
    return ResidentAgyPool(
        "unused", ResidentHomeStore(tmp_path),
        policy=PoolPolicy(frame_clamp_bytes=MIN_FRAME_BYTES),
        deps=PoolDeps(source_home=tmp_path, total_mem_fn=lambda: 0, free_mem_fn=lambda: 0),
    )


def _context(prompt: str) -> TurnContext:
    return TurnContext(
        model="gemini-4-neon", effort="high", prompt=prompt, owner_hash="owner",
        handler=SimpleNamespace(headers={"X-DSH-Chat-ID": "chat-42"}),
    )


def test_fallback_frame_oversize_logs_encoded_frame_bytes(
    pool: ResidentAgyPool, sink: list[str],
) -> None:
    ctx = _context("я" * (MIN_FRAME_BYTES + 1))
    encoded_frame_bytes = len(AgyStreamJsonDriver().encode_turn(ctx.prompt))
    assert encoded_frame_bytes > MIN_FRAME_BYTES
    assert pool.execute_if_eligible(ctx, None) is None
    (decision,) = sink
    assert decision.startswith("agy_resident_pool_decision action=fallback reason=frame_oversize ")
    assert f"frame_bytes={encoded_frame_bytes}" in decision.split()


@pytest.mark.parametrize(("measured", "expected"), [(None, 3), (0, 0)])
def test_fallback_uses_len_frame_when_encoded_frame_bytes_is_none(
    pool: ResidentAgyPool, sink: list[str], monkeypatch: pytest.MonkeyPatch,
    measured: int | None, expected: int,
) -> None:
    frame = PoolFrame("slot_reap_unconfirmed", frame=b"{}\n", encoded_frame_bytes=measured)
    monkeypatch.setattr(pool, "_acquire_slot", lambda *_, **_k: (None, "fallback", frame, None, None))
    assert pool.execute_if_eligible(_context("hi"), None) is None
    (decision,) = sink
    assert "action=fallback reason=slot_reap_unconfirmed" in decision
    assert f"frame_bytes={expected}" in decision.split()
