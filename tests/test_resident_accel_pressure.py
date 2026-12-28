from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from threading import Barrier
from time import monotonic
from typing import Never, cast

import pytest

from adapters.stdio_drivers.agy_pool_usage import PoolTurnUsageTracker
from adapters.stdio_drivers.agy_slot_factory import (
    SlotCreateRequest, SlotFactoryDeps, create_agy_slot,
)
from adapters.stdio_drivers.agy_demand_standby_adapter import build_agy_profile_key
from adapters.stdio_drivers.agy_pool_wiring import DefaultPoolStandby
from adapters.stdio_drivers.agy_stream_driver import AgyStreamJsonDriver, PoolDeps, ResidentAgyPool
from core.agy_resident_home import PoolPolicy, ResidentAffinityKey, ResidentHomeStore
from core.agy_turn_policy import (
    RESIDENT_CHUNKING_FLAG, AgyTurnPolicy, format_effective_policy_receipt,
    resolve_turn_policy,
)
from core.backend_adapter import TurnContext
from core.stdio_resident.pressure_admission import (
    AdmissionDecision, PressureAdmissionRegistry,
)
from core.stdio_resident.resident_accel_policy import (
    COMPACT_TOOL_SCHEMA_MODE_FLAG, ResidentAccelPolicy, load_resident_accel_policy, resolve_resident_accel_policy,
)
from core.stdio_resident.resident_turn_metrics import (
    ResidentTurnTimer, format_timing_log_line,
)
from core.stdio_resident.standby_runtime import StandbyRuntime
from core.turn_usage import UsageScope, UsageUpdate


def test_defaults_terse_and_no_hub_fallback(tmp_path: Path) -> None:
    default = ResidentAccelPolicy()
    assert not default.is_any_enabled()
    assert default.compact_tool_schema_mode == 'off'
    assert (default.max_standby_slots_total, default.max_standby_rss_mb) == (1, 512)
    assert default.min_free_mem_pct == 20
    assert resolve_resident_accel_policy(None, {}) == default
    terse = resolve_resident_accel_policy({COMPACT_TOOL_SCHEMA_MODE_FLAG: 'terse'}, {})
    assert terse.compact_tool_schema_mode == 'off'
    assert terse.policy_digest() == default.policy_digest()
    env = {'HUB_RESIDENT_TIMING': '1', 'HUB_RESIDENT_PRESSURE_ADMISSION': '1'}
    assert load_resident_accel_policy(tmp_path / 'missing.json', env=env) == default


def test_corrupt_policy_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / 'policy.json'
    path.write_text('{broken', encoding='utf-8')
    loaded = load_resident_accel_policy(path, env={})
    resolved = resolve_resident_accel_policy(None, {}, corrupt=True)
    for policy in (loaded, resolved):
        assert policy.corrupt
        assert not policy.is_any_enabled()
        assert policy.compact_tool_schema_mode == 'off'


def test_chunking_cannot_be_forced() -> None:
    policy = resolve_turn_policy(
        {RESIDENT_CHUNKING_FLAG: True}, {},
        bool_resolver=lambda k, e, s: (True, 'force'),
    )
    assert format_effective_policy_receipt(policy)['C'] is False


@pytest.mark.parametrize(('free_pct', 'expected'), [(40, True), (20, False), (15, False)])
def test_pressure_floor(free_pct: int, expected: bool) -> None:
    registry = PressureAdmissionRegistry()
    decision = registry.try_reserve(
        kind='standby', reserve_mb=250, observed_rss_mb=100,
        total_host_mb=32768, free_mem_pct=free_pct,
        policy=PoolPolicy(max_slots=20, max_rss_mb=512, min_free_mem_pct=20),
    )
    assert decision.admitted is expected
    assert registry.snapshot().reserved_mb == (250 if expected else 0)
    assert registry.release(decision.reservation_id) is expected
    assert registry.snapshot().active_count == 0


def test_atomic_reserve_and_double_release() -> None:
    registry = PressureAdmissionRegistry()
    gate = Barrier(10)
    policy = PoolPolicy(max_slots=20, max_rss_mb=512, min_free_mem_pct=20)

    def compete(_: int) -> AdmissionDecision:
        gate.wait(timeout=5)
        return registry.try_reserve(
            kind='foreground', reserve_mb=250, observed_rss_mb=200,
            total_host_mb=32768, free_mem_pct=40, policy=policy,
            max_total_rss_mb=512,
        )

    with ThreadPoolExecutor(max_workers=10) as workers:
        decisions = list(workers.map(compete, range(10)))
    winners = [d for d in decisions if d.admitted]
    assert len(winners) == 1
    snapshot = registry.snapshot()
    assert (snapshot.active_count, snapshot.foreground_count) == (1, 1)
    assert (snapshot.standby_count, snapshot.reserved_mb) == (0, 250)
    token = winners[0].reservation_id
    assert token is not None
    assert registry.release(token)
    assert not registry.release(token)
    assert not registry.release(None)
    assert registry.snapshot().reserved_mb == 0
    assert registry.snapshot().active_count == 0


def _profile(
    *, model: str = 'gemini-helium', effort: str = 'high', owner: str = 'owner',
    cwd: str = '/work', home: str = '/home/a', env: str = 'env',
    argv: str = 'argv', digest: str = 'd1', review: str = 'standard',
):
    return build_agy_profile_key(
        model=model, effort=effort, owner_hash=owner, cwd=cwd, home_dir=home,
        isolation_mode='emulate', has_attachments=False, env_digest=env,
        argv_digest=argv, policy_digest=digest, review_profile=review,
    )


def test_profile_isolation() -> None:
    profiles = [
        _profile(), _profile(model='other'), _profile(effort='low'),
        _profile(owner='other'), _profile(cwd='/other'), _profile(home='/home/b'),
        _profile(env='other'), _profile(argv='other'), _profile(digest='d2'),
        _profile(review='review'),
    ]
    assert len(set(profiles)) == len(profiles)
    assert _profile() == profiles[0]


class _WarmAdapter:
    def __init__(self) -> None:
        self.disposed: list[object] = []

    def spawn_warm(self, profile: object, *, timeout_s: float) -> object:
        return object()

    def is_alive(self, handle: object) -> bool:
        return handle not in self.disposed

    def claim(self, handle: object) -> object:
        return handle

    def dispose(self, handle: object) -> None:
        assert handle not in self.disposed
        self.disposed.append(handle)

    def rss_mb(self, handle: object) -> float:
        return 64.0


def _warm(runtime: StandbyRuntime, policy: ResidentAccelPolicy, digest: str) -> None:
    assert runtime.submit_demand(_profile(digest=digest), policy, policy_digest=digest)
    deadline = monotonic() + 2.0
    while runtime.stats().live_standby_slots != 1:
        assert monotonic() < deadline, 'standby slot was not published'


def test_standby_cap_flip_disable_and_preemption() -> None:
    adapter = _WarmAdapter()
    runtime = StandbyRuntime({'agy': adapter})
    enabled = ResidentAccelPolicy(
        demand_standby_enabled=True, pressure_admission_enabled=True,
        max_standby_slots_total=1,
    )
    try:
        runtime.sync_policy(enabled, 'd1')
        _warm(runtime, enabled, 'd1')
        runtime.submit_demand(_profile(owner='b'), enabled, policy_digest='d1')
        assert runtime.stats().live_standby_slots <= 1
        generation = runtime.stats().policy_generation
        runtime.sync_policy(enabled, 'd2')
        assert runtime.stats().policy_generation > generation
        assert runtime.stats().policy_digest == 'd2'
        assert runtime.stats().live_standby_slots == 0
        assert runtime.stats().flip_drains >= 1
        _warm(runtime, enabled, 'd2')
        killed = runtime.preempt_for_foreground()
        assert killed >= 0
        assert runtime.stats().preemptions == 1
        assert runtime.stats().live_standby_slots == 0
        _warm(runtime, enabled, 'd2')
        runtime.sync_policy(ResidentAccelPolicy(), 'off')
        assert runtime.stats().live_standby_slots == 0
        assert len(adapter.disposed) >= 1
    finally:
        runtime.drain_and_shutdown()


def test_backwards_clock_and_zero_vs_null() -> None:
    ticks = count(100.0, -1.0)
    timer = ResidentTurnTimer(clock=lambda: next(ticks))
    timer.mark('slot_home_ready')
    timer.mark('spawn_done')
    timer.mark('first_stdout')
    timer.mark('turn_done')
    timer.set_flags(standby_hit=True, resumed=False)
    stats = timer.finalize()
    fields = stats.to_log_fields()
    durations = [v for k, v in fields.items() if k.endswith('_ms') and v is not None]
    assert durations
    assert all(isinstance(v, (int, float)) and v >= 0.0 for v in durations)
    zero = format_timing_log_line(stats, req_id='req-1', model='gemini-helium',
                                  cache_read_tokens=0, enabled=True)
    unknown = format_timing_log_line(stats, req_id='req-1', model='gemini-helium',
                                     cache_read_tokens=None, enabled=True)
    assert zero is not None and 'cache_read_tokens=0' in zero
    assert unknown is not None and 'cache_read_tokens=null' in unknown


def test_usage_once_per_attempt() -> None:
    update = UsageUpdate(input_tokens=100, output_tokens=20, cache_read_tokens=0,
                         scope=UsageScope.TURN_SNAPSHOT)
    counter = UsageUpdate(input_tokens=900, output_tokens=800, cache_read_tokens=700,
                          scope=UsageScope.SESSION_COUNTER)
    tracker = PoolTurnUsageTracker()
    tracker.observe(update)
    tracker.observe(update)
    tracker.observe(counter)
    projection = tracker.usage_log_projection(req_id='req-1')
    assert projection is not None
    assert projection['input_tokens'] == 100
    assert projection['output_tokens'] == 20
    assert projection['cache_read_tokens'] == 0
    assert tracker.usage_log_projection(req_id='req-1') is None
    second = PoolTurnUsageTracker()
    second.observe(update)
    assert second.format_usage_log_line(req_id='req-2') is not None
    assert second.format_usage_log_line(req_id='req-2') is None


def test_slot_runtime_error_preserves_home(tmp_path: Path) -> None:
    home = tmp_path / 'slot'
    pending: list[Path] = []

    class Homes:
        def prepare_slot_home(self, key: ResidentAffinityKey, gen: int, source_home: Path) -> Path:
            home.mkdir()
            return home

        def remove_slot_home(self, home_dir: Path) -> None:
            home_dir.rmdir()

    def fail(*args: object, **kwargs: object) -> Never:
        raise RuntimeError('reap pending')

    deps = SlotFactoryDeps(
        home_store=cast(ResidentHomeStore, cast(object, Homes())), driver=AgyStreamJsonDriver(),
        base_env={}, source_home=tmp_path, transport_factory=fail, clock=lambda: 1.0,
        standby_runtime=None, admission=None, launcher_path='agy',
        on_reap_pending=lambda: pending.append(home),
    )
    request = SlotCreateRequest(
        key=ResidentAffinityKey('owner', 'session', 'gemini-helium', 'high', 'standard'),
        ctx=TurnContext(model='gemini-helium', prompt='hi', effort='high', cwd=''),
        gen=1, fingerprint='fp', required_s=30, turn_policy=AgyTurnPolicy(),
        total_mem_mb=32768, free_mem_pct=50, observed_rss_mb=0,
    )
    assert create_agy_slot(deps, request) is None
    assert home.is_dir()
    assert pending == [home]


def test_default_pool_wires_admission_and_standby_without_di(tmp_path: Path) -> None:
    class _FakeTransport:
        pgid = 12345
        alive = staticmethod(lambda: True)
        rss_mb = staticmethod(lambda: 0)
        write_frame = staticmethod(lambda data, *, timeout_s=10.0, cancel_fn=None: None)
        iter_chunks = staticmethod(lambda timeout_s, *, cancel_fn=None: iter(()))
        terminate_group = staticmethod(lambda timeout_s: True)
        close = staticmethod(lambda: None)
        wait_for_pre_stdin_init = staticmethod(lambda timeout_s=5.0: (True, 0.0))
    src_home = tmp_path / 'source'
    (src_home / '.gemini').mkdir(parents=True)
    (src_home / '.gemini' / 'projects.json').write_text('{}', encoding='utf-8')
    pool = ResidentAgyPool('agy', ResidentHomeStore(homes := tmp_path / 'homes'), deps=PoolDeps(base_env={'HOME': str(tmp_path)}, source_home=src_home, transport_factory=lambda _a, _e, _c: _FakeTransport(), free_mem_fn=lambda: 80, total_mem_fn=lambda: 32768))
    try:
        assert isinstance(registry := pool._admission, PressureAdmissionRegistry) and isinstance(pool._standby_runtime, DefaultPoolStandby) and pool._owns_standby is True
        key = ResidentAffinityKey('owner', 'session', 'gemini-helium', 'high', 'standard')
        ctx = TurnContext(model='gemini-helium', prompt='hi', effort='high', cwd=str(tmp_path))
        slot = pool._create_slot(key, ctx, 1, 'fp', 30, turn_policy=AgyTurnPolicy(accel=ResidentAccelPolicy(pressure_admission_enabled=True, demand_standby_enabled=False)), total_mem_mb=32768, free_mem_pct=80, observed_rss_mb=0)
        assert slot is not None and registry.snapshot().active_count == 1
        slot.teardown_started, pool._reaping_count = True, pool._reaping_count + 1
        pool._finish_teardown(slot)
        assert registry.snapshot().active_count == 0 and registry.snapshot().reserved_mb == 0
        assert (boundary := registry.try_reserve(kind='foreground', reserve_mb=64, observed_rss_mb=0, total_host_mb=32768, free_mem_pct=100, policy=PoolPolicy(max_slots=20, max_rss_mb=512, min_free_mem_pct=20), min_free_mem_pct=100)).admitted is False and boundary.reason == 'low_free_mem'
    finally:
        pool.shutdown()
    assert not list(homes.rglob('slot-*'))
