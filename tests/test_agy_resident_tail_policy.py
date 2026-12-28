import logging
from stat import S_IMODE

import pytest

from adapters.stdio_drivers.agy_admission import (
    PendingAdmissionTable, PendingReservation, admit_slot_unlocked,
    can_admit_slot, compute_live_capacity, is_unlocked_admit_enabled,
)
from adapters.stdio_drivers.agy_standby_adapter import (
    AgyStandbyAdapter, agy_standby_profile, is_agy_demand_standby_enabled,
)
from core.agy_resident_home import PoolPolicy
from core.malformed_tool_policy import (
    build_sse_terminal_error, decide_malformed_tool_action,
    is_typed_tool_error_enabled, should_keep_slot_on_parse_error,
)
from core.sse_terminal_contract import EmissionState
from core.turn_phase_span import (
    TURN_PHASE_SPAN_ENV, TurnPhaseSpan, emit_span_finish, emit_span_start,
    is_turn_phase_span_enabled, reset_span_emit_error_count,
    span_emit_error_count, start_turn_span,
)


def test_flags_default_off_and_empty_env_override():
    assert is_turn_phase_span_enabled(env={}, dynamic={}) is False
    assert is_unlocked_admit_enabled(env={}, dynamic={}) is False
    assert is_agy_demand_standby_enabled(env={}, dynamic={}) is False
    assert is_typed_tool_error_enabled(env={}, dynamic={}) is False
    dynamic = {'turn_phase_span_enabled': True, TURN_PHASE_SPAN_ENV: True}
    assert is_turn_phase_span_enabled(env={}, dynamic=dynamic) is True
    assert is_turn_phase_span_enabled(env={TURN_PHASE_SPAN_ENV: ''}, dynamic=dynamic) is False


def make_span():
    return TurnPhaseSpan('req', 'model', 'chat', True, True, 10.0)


@pytest.mark.parametrize('tokens, expected', [
    (None, None), (0, 0), (30073, 30073), (True, None), (-1, None),
])
def test_cache_read_tokens(tokens, expected):
    span = make_span()
    span.record_cache_read(tokens)
    actual = span.to_log_fields()['cache_read_tokens']
    assert actual == expected and type(actual) is type(expected)


def test_record_phase_validation_and_rounding():
    span = make_span()
    baseline = make_span()
    for invalid in (-1.0, float('nan'), float('inf')):
        span.record_phase('slot_prep', invalid)
        assert span.to_log_fields() == baseline.to_log_fields()
    span.record_phase('slot_prep', 12.346)
    rounded = make_span()
    rounded.record_phase('slot_prep', 12.35)
    assert span.to_log_fields() != baseline.to_log_fields()
    assert span.to_log_fields() == rounded.to_log_fields()
    lower = make_span()
    lower.record_phase('slot_prep', 12.34)
    assert span.to_log_fields() != lower.to_log_fields()


def test_disabled_span_does_not_emit():
    span = start_turn_span('req', 'model', 'chat', True, env={}, dynamic={}, clock=lambda: 10.0)
    assert emit_span_start(span) is False
    span.finish('ok', 'done', 11.0)
    assert emit_span_finish(span) is False


class BrokenHandler(logging.Handler):
    def emit(self, record):
        raise RuntimeError('logger failure')


def test_span_redaction_and_emit_errors():
    span = TurnPhaseSpan('sk-abc12345', 'model', 'chat', True, True, 10.0)
    logger = logging.Logger('test.agy.span', level=logging.DEBUG)
    logger.addHandler(BrokenHandler())
    reset_span_emit_error_count()
    try:
        assert emit_span_start(span, logger=logger) is False
        first = span_emit_error_count()
        assert first > 0
        span.finish('error', 'sk-abc12345', 11.0)
        fields = span.to_log_fields()
        assert fields['request_id'] == '[redacted]'
        assert fields['reason'] == '[redacted]'
        assert emit_span_finish(span, logger=logger) is False
        assert span_emit_error_count() > first
    finally:
        reset_span_emit_error_count()
    assert span_emit_error_count() == 0


def test_reaping_blocks_admission_until_released():
    policy = PoolPolicy(max_slots=3, max_rss_mb=512)
    counts = dict(resident_count=2, standby_count=0, pending_count=0)
    assert compute_live_capacity(2, 0, 0, 1) == 3
    assert can_admit_slot(policy, 8192, 80, **counts, reaping_count=1) is False
    assert can_admit_slot(policy, 8192, 80, **counts, reaping_count=0) is True


def test_pending_duplicate_and_stale_epoch():
    table = PendingAdmissionTable()
    live, _ = table.try_reserve('slot', can_admit_fn=lambda n: True, clock=lambda: 1.0)
    assert live is not None
    duplicate, _ = table.try_reserve('slot', can_admit_fn=lambda n: True, clock=lambda: 2.0)
    assert duplicate is None
    stale = PendingReservation('slot', live.reservation_epoch + 99, 0.0)
    assert table.verify_and_release(stale) is False
    assert table.has_key('slot') and table.count() == 1
    assert table.verify_and_release(live) is True
    assert not table.has_key('slot') and table.count() == 0


class TrackingLock:
    held = False
    entries = 0

    def acquire(self):
        assert not self.held
        self.held = True
        self.entries += 1
        return True

    def release(self):
        assert self.held
        self.held = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def test_unlocked_publish_race_discards_outside_lock():
    table, lock = PendingAdmissionTable(), TrackingLock()
    candidate = object()
    observed, discarded = set(), []

    def observe(name, value):
        observed.add((name, lock.held))
        return value

    outcome = admit_slot_unlocked(
        pending_table=table, pool_lock=lock, slot_key='slot',
        is_admissible=lambda *_: True, live_counts=lambda: (0, 0, 0),
        policy=PoolPolicy(max_slots=3, max_rss_mb=512),
        total_mem_fn=lambda: observe('total', 8192),
        free_mem_fn=lambda: observe('free', 80),
        create_fn=lambda: observe('create', candidate),
        publish_fn=lambda *_: False,
        on_discard=lambda obj: discarded.append((obj, lock.held)),
        clock=lambda: 10.0,
    )
    assert outcome.reason == 'publish_race'
    assert lock.entries > 0 and not lock.held
    assert observed == {('total', False), ('free', False), ('create', False)}
    assert discarded == [(candidate, False)]
    assert table.count() == 0


class FakeTransport:
    pid = 12345
    closed = False

    def is_alive(self):
        return not self.closed

    pgid = 4242

    def poll(self):
        return 0 if self.closed else None

    def close(self):
        self.closed = True


def test_standby_spawn_failure_and_warm_lifecycle(tmp_path):
    profile = agy_standby_profile(
        model='gemini-3-pro', effort='high', is_zero_canon=True,
        env_digest='a' * 64, emulate_tools=True,
    )
    assert agy_standby_profile(model='gemini-3-pro', effort='high', is_zero_canon=False, env_digest='a' * 64, emulate_tools=False) is None
    assert profile is not None
    adapter = AgyStandbyAdapter(spawn_fn=None, base_temp_dir=tmp_path)
    with pytest.raises(RuntimeError, match='^agy_standby_spawn_unconfigured$'):
        adapter.spawn_warm(profile)
    assert not list(tmp_path.glob('agy-standby-*'))

    transport = FakeTransport()
    adapter = AgyStandbyAdapter(
        spawn_fn=lambda *args, **kwargs: transport,
        rss_bytes_fn=lambda *_: 128 * 1024 * 1024, base_temp_dir=tmp_path,
    )
    handle = adapter.spawn_warm(profile)
    home, = tmp_path.glob('agy-standby-*')
    assert home.is_dir() and S_IMODE(home.stat().st_mode) == 0o700
    assert adapter.is_alive(handle) is True
    assert adapter.claim(handle) is handle
    assert adapter.rss_mb(handle) == 128.0
    foreign = tmp_path / 'agy-standby-foreign'
    foreign.mkdir()
    adapter.dispose(handle)
    assert not home.exists()
    assert foreign.is_dir()


@pytest.mark.parametrize('override, reason', [
    ({}, 'ok'),
    ({'typed_error_enabled': False}, 'disabled'),
    ({'parse_error': False}, 'not_parse_error'),
    ({'is_alive': False}, 'dead_transport'),
    ({'owns_slot': False}, 'not_owner'),
    ({'lane_poisoned': True}, 'lane_poisoned'),
    ({'clean_boundary': False}, 'dirty_boundary'),
])
def test_slot_retention(override, reason):
    conditions = dict(is_alive=True, owns_slot=True, lane_poisoned=False,
                      clean_boundary=True, parse_error=True, typed_error_enabled=True)
    conditions.update(override)
    verdict = should_keep_slot_on_parse_error(**conditions)
    assert verdict.keep_slot is (reason == 'ok')
    assert verdict.reason == reason


@pytest.mark.parametrize('enabled, out, expected', [
    (False, {'rc': 1, 'err': 'malformed tool_call'}, 'proxy_error'),
    (True, {'rc': 1, 'err': 'malformed tool_call'}, 'TOOL_PARSE_ERROR'),
    (True, {'rc': 1, 'error_kind': 'tool_parse_error'}, 'TOOL_PARSE_ERROR'),
    (True, {'rc': 1, 'err': 'segfault'}, 'proxy_error'),
])
def test_sse_terminal_error(enabled: bool, out: dict[str, object], expected: str) -> None:
    terminal = build_sse_terminal_error(out, 'agy', typed_enabled=enabled)
    assert terminal['type'] == expected
    assert terminal['code'] == 502


def test_malformed_tool_emission_states() -> None:
    none = decide_malformed_tool_action(EmissionState.NONE, True)
    reasoning = decide_malformed_tool_action(EmissionState.REASONING, True)
    content = decide_malformed_tool_action(EmissionState.CONTENT, True)
    assert none.should_retry is True and none.action == 'RETRY_PRE_EMISSION'
    assert reasoning.should_retry is False and reasoning.action == 'TERMINAL_ERROR_AFTER_REASONING'
    assert content.should_retry is False and content.action == 'TERMINAL_ERROR_POST_EMISSION_NO_RETRY'
