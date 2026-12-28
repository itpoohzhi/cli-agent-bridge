import random
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from adapters.stdio_drivers.agy_admission import (
    PendingAdmissionTable,
    admit_slot_unlocked,
)
from adapters.stdio_drivers.agy_resident_turn import evaluate_parse_error_retention
from adapters.stdio_drivers.agy_standby_adapter import (
    agy_standby_profile,
    claim_agy_standby,
    set_agy_standby_pool,
)
from adapters.stdio_drivers.agy_stream_driver import NdjsonLineBuffer
from core import hub_shutdown_hooks
from core.agy_resident_home import PoolPolicy
from core.backend_adapter import TurnResult
from core.malformed_tool_policy import build_sse_terminal_error
from core.turn_phase_span import (
    emit_span_start,
    reset_span_emit_error_count,
    start_turn_span,
)


def test_hub_shutdown_hooks_reaches_agy_standby_pool(monkeypatch):
    shutdown = Mock()
    monkeypatch.setattr(hub_shutdown_hooks, "shutdown_agy_standby_pool", shutdown)
    descriptor = next(
        d for d in hub_shutdown_hooks.default_auxiliary_descriptors()
        if d.name == "agy_standby_pool"
    )
    assert descriptor.hook is not None
    descriptor.hook()
    shutdown.assert_called_once()


def test_unlocked_admit_allows_concurrent_lock_acquisition():
    pool_lock = threading.RLock()
    table = PendingAdmissionTable()
    policy = PoolPolicy(max_slots=4, max_rss_mb=512)
    entered = threading.Event()
    release = threading.Event()
    publish_calls = 0

    def create_fn():
        entered.set()
        assert release.wait(timeout=2.0)
        return object()

    def publish_fn(slot):
        nonlocal publish_calls
        publish_calls += 1
        return True

    def admit():
        return admit_slot_unlocked(
            table, pool_lock, "cold", lambda: True, lambda: (0, 0, 0),
            policy, lambda: 8192, lambda: 80, create_fn, publish_fn, lambda _: None,
        )

    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(admit)
        try:
            assert entered.wait(timeout=2.0)
            assert pool_lock.acquire(blocking=False)
            pool_lock.release()
        finally:
            release.set()
        res = worker.result(timeout=2.0)

    assert res.reason == "admitted"
    assert table.count() == 0
    assert publish_calls == 1


def test_kill_switches_off_restore_baseline(monkeypatch):
    for key in (
        "BRIDGE_AGY_DEMAND_STANDBY_ENABLED",
        "BRIDGE_AGY_UNLOCKED_ADMIT_ENABLED",
        "BRIDGE_SSE_TYPED_TOOL_ERROR_ENABLED",
        "BRIDGE_TURN_PHASE_SPAN_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)

    old = set_agy_standby_pool(None)
    try:
        prof = agy_standby_profile(model="gemini-helium", effort="high", is_zero_canon=False, env_digest="abc", emulate_tools=True)
        assert claim_agy_standby(prof, env={}) is None
        error = {"rc": 1, "err": "malformed tool_call"}
        baseline = build_sse_terminal_error(error, "agy", typed_enabled=None)
        assert baseline["type"] == "proxy_error"
        span = start_turn_span("r1", "m", "hit_cold", True, env={})
        assert emit_span_start(span) is False

        monkeypatch.setenv("BRIDGE_SSE_TYPED_TOOL_ERROR_ENABLED", "1")
        typed = build_sse_terminal_error(error, "agy", typed_enabled=None)
        assert typed["type"] == "TOOL_PARSE_ERROR"

        monkeypatch.delenv("BRIDGE_SSE_TYPED_TOOL_ERROR_ENABLED")
        restored = build_sse_terminal_error(error, "agy", typed_enabled=None)
        assert restored["type"] == "proxy_error"
    finally:
        reset_span_emit_error_count()
        set_agy_standby_pool(old)


def test_ndjson_chunk_boundary_invariance():
    stream = (
        b'{"event":"init"}\n'
        b'{"event":"error","msg":"malformed tool_call"}\n'
        b'{"event":"result","ok":false}\n'
    )
    rng = random.Random(42)
    random_chunks = []
    offset = 0
    while offset < len(stream):
        size = rng.randint(1, 13)
        random_chunks.append(stream[offset:offset + size])
        offset += size

    modes = (
        [stream],
        [stream[i:i + 1] for i in range(len(stream))],
        [stream[i:i + 7] for i in range(0, len(stream), 7)],
        random_chunks,
    )
    expected = stream.decode("utf-8").splitlines()
    decisions = []
    for chunks in modes:
        buffer = NdjsonLineBuffer()
        lines = [line for chunk in chunks for line in buffer.feed(chunk)]
        assert lines == expected
        decision = evaluate_parse_error_retention(
            result=TurnResult(state="error", rc=1, err=lines[1]),
            is_alive=True,
            owns_slot=True,
            lane_poisoned=False,
            clean_boundary=True,
            base_env={"BRIDGE_SSE_TYPED_TOOL_ERROR_ENABLED": "1"},
        )
        decisions.append(decision)

    assert decisions == [decisions[0]] * 4
