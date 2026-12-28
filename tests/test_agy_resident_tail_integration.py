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


def test_concurrent_distinct_keys_respect_cap_one():
    from concurrent.futures import ThreadPoolExecutor
    from adapters.stdio_drivers.agy_admission import admit_slot_unlocked
    pool_lock = threading.RLock()
    table = PendingAdmissionTable()
    policy = PoolPolicy(max_slots=1, max_rss_mb=512)
    barrier = threading.Barrier(2)
    slots: set[str] = set()

    def run(key: str) -> str:
        def _mem() -> int:
            try:
                barrier.wait(timeout=1.0)
            except threading.BrokenBarrierError:
                pass
            return 8192

        def _publish(_obj: object) -> bool:
            slots.add(key)
            return True

        out = admit_slot_unlocked(
            table, pool_lock, key, lambda: key not in slots,
            lambda: (len(slots), 0, 0), policy, _mem, lambda: 80,
            lambda: object(), _publish, lambda _o: None,
        )
        return out.reason

    with ThreadPoolExecutor(max_workers=2) as ex:
        reasons = sorted(ex.map(run, ("k1", "k2")))
    assert reasons == ["admitted", "budget_denied"]
    assert table.count() == 0


class _FakeStore:
    def prepare_slot_home(self, _key, gen, _src):
        d = self._base / f"slot-{gen}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def remove_slot_home(self, _home):
        return None

    def __init__(self, base):
        self._base = base


class _FakeProc:
    pgid = 111

    def is_alive(self) -> bool:
        return True

    def terminate_group(self, *_args, **_kwargs) -> bool:
        return True


def test_resident_pool_admit_new_off_and_on(tmp_path):
    from adapters.stdio_drivers.agy_stream_driver import PoolDeps, ResidentAgyPool
    from core.agy_resident_home import ResidentAffinityKey
    from core.backend_adapter import TurnContext
    for mode in ("0", "1"):
        base = tmp_path / mode
        base.mkdir()
        deps = PoolDeps(
            transport_factory=lambda _a, _e, _c: _FakeProc(),
            total_mem_fn=lambda: 8192,
            free_mem_fn=lambda: 80,
            base_env={"BRIDGE_AGY_UNLOCKED_ADMIT_ENABLED": mode, "BRIDGE_TURN_PHASE_SPAN_ENABLED": "1"},
            source_home=base,
        )
        pool = ResidentAgyPool("/bin/echo", _FakeStore(base), policy=PoolPolicy(max_slots=3, max_rss_mb=512), deps=deps)
        key = ResidentAffinityKey("owner", f"sub-{mode}", "gemini-helium", "high")
        ctx = TurnContext(model="gemini-helium", effort="high", prompt="hi", emulate_tools=True)
        span = start_turn_span("r1", "gemini-helium", "hit_cold", True, env={"BRIDGE_TURN_PHASE_SPAN_ENABLED": "1"})
        slot = pool._admit_new(key, ctx, 1, "fp", 60, span=span)
        assert slot is not None
        assert key.canonical_key() in pool._slots
        assert span.admit_lock_wait_ms is not None
        assert span.slot_prep_ms is not None
        assert span.prewrite_sqlite_ms is not None
        assert span.spawn_ms is not None


def test_resident_pool_unlocked_publish_rejects_drain(tmp_path):
    from adapters.stdio_drivers.agy_stream_driver import PoolDeps, ResidentAgyPool
    from core.agy_resident_home import ResidentAffinityKey
    from core.backend_adapter import TurnContext
    pool_ref: list[ResidentAgyPool] = []

    def _spawn(_a, _e, _c):
        pool_ref[0]._draining = True
        return _FakeProc()

    deps = PoolDeps(
        transport_factory=_spawn,
        total_mem_fn=lambda: 8192,
        free_mem_fn=lambda: 80,
        base_env={"BRIDGE_AGY_UNLOCKED_ADMIT_ENABLED": "1"},
        source_home=tmp_path,
    )
    pool = ResidentAgyPool("/bin/echo", _FakeStore(tmp_path), policy=PoolPolicy(max_slots=3, max_rss_mb=512), deps=deps)
    pool_ref.append(pool)
    key = ResidentAffinityKey("owner", "sub-d", "gemini-helium", "high")
    ctx = TurnContext(model="gemini-helium", effort="high", prompt="hi", emulate_tools=True)
    assert pool._admit_new(key, ctx, 1, "fp", 60) is None
    assert key.canonical_key() not in pool._slots


def test_wrap_ttft_activity_records_once():
    from adapters.stdio_drivers.agy_resident_turn import wrap_ttft_activity
    from core.backend_adapter import TurnContext
    ticks = iter([10.0, 10.25, 11.5])
    def clock() -> float:
        return next(ticks)
    span = start_turn_span("r1", "gemini-helium", "hit_cold", True, env={"BRIDGE_TURN_PHASE_SPAN_ENABLED": "1"}, clock=clock)
    seen: list[str] = []
    ctx = TurnContext(model="gemini-helium", effort="high", prompt="hi", emulate_tools=True, on_activity=seen.append)
    wrapped = wrap_ttft_activity(ctx, span, clock)
    assert wrapped.on_activity is not None
    wrapped.on_activity("tok1")
    wrapped.on_activity("tok2")
    assert span.ttft_ms == 250.0
    assert seen == ["tok1", "tok2"]


def test_standby_dispose_refuses_foreign_parent(tmp_path):
    from adapters.stdio_drivers.agy_standby_adapter import AgyStandbyAdapter, AgyWarmHandle
    allowed = tmp_path / "allowed"
    foreign = tmp_path / "foreign" / "agy-standby-123"
    allowed.mkdir()
    foreign.mkdir(parents=True)
    prof = agy_standby_profile(model="gemini-helium", effort="high", is_zero_canon=False, env_digest="x", emulate_tools=True)
    assert prof is not None
    adapter = AgyStandbyAdapter(base_temp_dir=allowed)
    handle = AgyWarmHandle(transport=_FakeProc(), profile=prof, home_dir=foreign, pgid=111)
    adapter.dispose(handle)
    assert foreign.is_dir()
