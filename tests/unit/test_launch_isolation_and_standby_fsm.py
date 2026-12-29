"""L1 unit tests for the launch isolation boundary and the standby lease FSM."""

from __future__ import annotations

import itertools
import json

import pytest

from core.launch_isolation_boundary import (
    EMULATE_ISOLATION_SETTINGS_JSON,
    LaunchIsolationRequest,
    apply_isolation_flags,
    evaluate_launch_isolation,
    verify_argv,
)
from core.stdio_resident.standby_lease_fsm import LeaseKey, StandbyLeaseRegistry

LANE = "claude"
VIOLATION_VERDICTS = frozenset({"enforced_refusal", "audit_violation"})
TAIL = ("--", "--mode", "bypass", "--settings", "{}", "prompt text")
DIRTY_ARGV = (
    "agent-cli",
    "--mode",
    "bypass",
    "--settings",
    "{}",
    "--disable-slash-commands",
    "--model",
    "model-x",
    *TAIL,
)
MATRIX = list(
    itertools.product((False, True), (False, True), (False, True), ("audit", "enforce"))
)


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _request(**overrides: object) -> LaunchIsolationRequest:
    params: dict[str, object] = {
        "lane": LANE,
        "emulate_tools": True,
        "mode": "enforce",
    }
    params.update(overrides)
    return LaunchIsolationRequest(**params)


def _split(argv: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    index = argv.index("--")
    return argv[:index], argv[index:]


def _isolated_argv() -> tuple[str, ...]:
    decision = evaluate_launch_isolation(_request())
    return tuple(apply_isolation_flags(DIRTY_ARGV, decision))


def _without_mode(argv: tuple[str, ...]) -> tuple[str, ...]:
    index = argv.index("--mode")
    return argv[:index] + argv[index + 2 :]


def _with_conflicting_mode(argv: tuple[str, ...]) -> tuple[str, ...]:
    head, tail = _split(argv)
    return (*head, "--mode", "bypass", *tail)


def _with_settings(argv: tuple[str, ...], value: str) -> tuple[str, ...]:
    index = argv.index("--settings")
    return (*argv[: index + 1], value, *argv[index + 2 :])


def _broken_argv(kind: str) -> tuple[str, ...]:
    argv = _isolated_argv()
    if kind == "missing-mode":
        return _without_mode(argv)
    if kind == "duplicate-mode":
        return _with_conflicting_mode(argv)
    if kind == "empty-object-settings":
        return _with_settings(argv, "{}")
    return _with_settings(argv, "")


BROKEN_KINDS = (
    "missing-mode",
    "duplicate-mode",
    "empty-object-settings",
    "blank-settings",
)


# --- launch isolation -----------------------------------------------------


@pytest.mark.parametrize(("emulate", "images", "zero_canon", "mode"), MATRIX)
def test_isolation_matrix(
    emulate: bool, images: bool, zero_canon: bool, mode: str
) -> None:
    request = _request(
        emulate_tools=emulate, has_images=images, zero_canon=zero_canon, mode=mode
    )
    decision = evaluate_launch_isolation(request)
    conflict = emulate and images and not zero_canon

    assert decision.allowed is (not (conflict and mode == "enforce"))
    if conflict:
        expected = "images_refused" if mode == "enforce" else "audit_violation"
        assert decision.verdict == expected
    else:
        assert decision.verdict not in VIOLATION_VERDICTS

    assert isinstance(decision.should_isolate_argv, bool)
    if emulate and not images and mode == "enforce":
        assert decision.should_isolate_argv is True
    if not emulate and not zero_canon:
        assert decision.should_isolate_argv is False

    assert evaluate_launch_isolation(request).fingerprint == decision.fingerprint


@pytest.mark.parametrize(("emulate", "images", "zero_canon", "mode"), MATRIX)
def test_argv_rewrite_follows_should_isolate(
    emulate: bool, images: bool, zero_canon: bool, mode: str
) -> None:
    decision = evaluate_launch_isolation(
        _request(
            emulate_tools=emulate, has_images=images, zero_canon=zero_canon, mode=mode
        )
    )
    if not decision.allowed:
        return
    argv = tuple(apply_isolation_flags(DIRTY_ARGV, decision))
    if decision.should_isolate_argv:
        assert argv != DIRTY_ARGV
        assert argv[argv.index("--mode") + 1] == "plan"
    else:
        assert argv == DIRTY_ARGV


@pytest.mark.parametrize("mode", ["audit", "enforce"])
def test_fingerprint_is_sensitive_to_emulation(mode: str) -> None:
    emulated = evaluate_launch_isolation(_request(mode=mode))
    native = evaluate_launch_isolation(_request(mode=mode, emulate_tools=False))
    assert emulated.fingerprint != native.fingerprint


@pytest.mark.parametrize("emulate", [False, True])
@pytest.mark.parametrize("images", [False, True])
def test_mode_off_never_isolates(emulate: bool, images: bool) -> None:
    decision = evaluate_launch_isolation(
        _request(emulate_tools=emulate, has_images=images, mode="off")
    )
    assert decision.allowed is True
    assert decision.should_isolate_argv is False
    assert decision.isolation_tag == "off"


def test_emulated_images_opt_in_is_allowed_and_isolated() -> None:
    decision = evaluate_launch_isolation(
        _request(has_images=True, allow_emulate_images=True)
    )
    assert decision.allowed is True
    assert decision.should_isolate_argv is True
    assert decision.verdict not in VIOLATION_VERDICTS


def test_apply_flags_strips_conflicts_and_preserves_tail() -> None:
    argv = _isolated_argv()
    head, tail = _split(argv)

    assert tail == TAIL
    assert "bypass" not in head
    assert "{}" not in head
    assert head.count("--mode") == 1
    assert head[head.index("--mode") + 1] == "plan"
    assert head.count("--settings") == 1
    settings = head[head.index("--settings") + 1]
    assert json.loads(settings) == json.loads(EMULATE_ISOLATION_SETTINGS_JSON)
    assert head.count("--disable-slash-commands") <= 1
    assert head[head.index("--model") + 1] == "model-x"

    verified = verify_argv(argv, _request())
    assert verified.allowed is True
    assert verified.verdict == "ok"


STRICT_BROKEN_KINDS = tuple(k for k in BROKEN_KINDS if k != "empty-object-settings")


@pytest.mark.parametrize("kind", STRICT_BROKEN_KINDS)
def test_verify_argv_refuses_in_enforce(kind: str) -> None:
    decision = verify_argv(_broken_argv(kind), _request(mode="enforce"))
    assert decision.allowed is False
    assert decision.verdict == "enforced_refusal"
    assert decision.reason or decision.missing_flags


@pytest.mark.parametrize("kind", STRICT_BROKEN_KINDS)
def test_verify_argv_warns_in_audit(kind: str) -> None:
    decision = verify_argv(_broken_argv(kind), _request(mode="audit"))
    assert decision.allowed is True
    assert decision.verdict == "audit_violation"


# --- standby lease FSM ----------------------------------------------------


def test_claim_bind_release_lifecycle() -> None:
    clock = FakeClock()
    registry = StandbyLeaseRegistry(clock=clock)
    assert registry.active_count() == 0

    record = registry.claim(1, "slot-0", "session-a")
    assert record.key.pool_generation == 1
    assert record.key.slot_id == "slot-0"
    assert record.session_key == "session-a"
    assert record.created_mono == clock.now
    assert record.expires_mono == pytest.approx(clock.now + 300.0)
    assert registry.active_count() == 1

    assert registry.bind(record.key, "session-a") is True
    assert registry.active_count() == 1
    assert registry.release(record.key) is True
    assert registry.active_count() == 0
    assert len(registry.active_leases()) == 0


def test_wrong_session_cannot_bind() -> None:
    registry = StandbyLeaseRegistry(clock=FakeClock())
    key = registry.claim(1, "slot-0", "session-a").key
    assert registry.bind(key, "session-b") is False
    assert registry.active_count() == 1
    assert registry.bind(key, "session-a") is True


def test_invalid_releases_are_noops() -> None:
    registry = StandbyLeaseRegistry(clock=FakeClock())
    key = registry.claim(1, "slot-0", "session-a").key
    invalid_keys = (
        LeaseKey(key.pool_generation, "slot-unknown", key.claim_seq),
        LeaseKey(key.pool_generation + 1, key.slot_id, key.claim_seq),
        LeaseKey(key.pool_generation, key.slot_id, key.claim_seq + 1),
    )
    for invalid in invalid_keys:
        assert registry.release(invalid) is False
        assert registry.active_count() == 1

    assert registry.release(key) is True
    assert registry.release(key) is False
    assert registry.active_count() == 0


def test_quarantine_release() -> None:
    registry = StandbyLeaseRegistry(clock=FakeClock())
    key = registry.claim(1, "slot-0", "session-a").key
    assert registry.release(key, reason="protocol_error", quarantine=True) is True
    record = registry.get(key)
    assert record is not None
    assert record.state == "quarantined"
    assert record.release_reason == "protocol_error"
    assert registry.active_count() == 0


def test_bind_fails_after_ttl_expiry() -> None:
    clock = FakeClock()
    registry = StandbyLeaseRegistry(default_ttl_s=10.0, clock=clock)
    key = registry.claim(1, "slot-0", "session-a").key
    clock.advance(11.0)
    assert registry.bind(key, "session-a") is False
    registry.reap_expired()
    assert registry.active_count() == 0


def test_reap_expired_quarantines_only_expired_leases() -> None:
    clock = FakeClock()
    registry = StandbyLeaseRegistry(default_ttl_s=100.0, clock=clock)
    short = registry.claim(1, "slot-0", "session-a", ttl_s=5.0).key
    live = registry.claim(1, "slot-1", "session-b").key
    assert tuple(registry.reap_expired()) == ()

    clock.advance(6.0)
    assert tuple(registry.reap_expired()) == (short,)
    record = registry.get(short)
    assert record is not None
    assert record.state == "quarantined"
    assert record.release_reason == "ttl_expired"
    assert registry.active_count() == 1
    assert registry.bind(live, "session-b") is True
    assert tuple(registry.reap_expired()) == ()


def test_reap_expired_accepts_explicit_now() -> None:
    clock = FakeClock()
    registry = StandbyLeaseRegistry(default_ttl_s=10.0, clock=clock)
    key = registry.claim(1, "slot-0", "session-a").key
    assert tuple(registry.reap_expired(now_mono=clock.now + 11.0)) == (key,)
    assert registry.active_count() == 0


def test_consecutive_sessions_reuse_slot_without_leaks() -> None:
    clock = FakeClock()
    registry = StandbyLeaseRegistry(clock=clock)
    used_keys: list[LeaseKey] = []
    for session in ("session-a", "session-b", "session-c"):
        key = registry.claim(1, "slot-0", session).key
        assert key not in used_keys
        for stale in used_keys:
            assert registry.release(stale) is False
        assert registry.active_count() == 1
        assert registry.bind(key, session) is True
        assert registry.release(key) is True
        assert registry.active_count() == 0
        used_keys.append(key)
        clock.advance(1.0)
    assert len(registry.active_leases()) == 0
