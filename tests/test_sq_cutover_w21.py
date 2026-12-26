# pyright: strict
"""Regression tests for the W21 SQ cutover and storage fixes."""
from __future__ import annotations

import errno
import json
import os
import plistlib
import signal
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from typing import NoReturn, cast
from unittest.mock import Mock, patch

import pytest

from core import sq_cache_lock, sq_composition, sq_route_gate, sq_storage_worker
from core.bridge_config_domain import merge_bridge_env
from core.http_post_context import PostRequestContext
from core.http_post_routing import PostRoute
from core.refusal_policy import SQGateRefusal
from core.sq_bundle_store import BundleState, CommitStatus, HealthBundleStore
from core.sq_cache_lock import LockedCacheMirror
from core.sq_cache_projection import CacheProjectionDelta
from core.sq_checkpoint import CheckpointEnvelope
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_legacy_quota import QuotaCircuitBreakerCache
from core.sq_storage_worker import StorageWorker
from core.sq_types import PairKey
from deploy import rollout_driver, sq_cutover
from deploy.rollout_model import Generation, RolloutError
from deploy.rollout_transaction import Config, Identity
from deploy.sq_cutover import CutoverError, prepare_cutover
from tests.sq_test_support import FakeClock, SqPaths, Stoppable, sq_isolation as sq_isolation
from tests.sq_test_support import sq_runtimes as sq_runtimes
from tests.test_sq_cutover import (
    BAN_UNTIL,
    CACHE,
    HEALTH,
    NOW,
    generation_paths,
    make_donor,
    make_generation,
    read_back_candidate,
    snapshot_files,
)

BUDGET, MAX_PAIRS = "BRIDGE_SQ_CUTOVER_BUDGET_S", "BRIDGE_SQ_MAX_PAIRS"


def _rollout(tmp_path: Path, donor: Generation, candidate: Generation) -> Config:
    control, proxy, agents = (tmp_path / name for name in ("port.txt", "proxy.plist", "LaunchAgents"))
    agents.mkdir()
    control.write_text(f"{donor.port}\n")
    proxy.write_bytes(plistlib.dumps({"Label": "proxy", "ProgramArguments": ["proxy", "--backend-port", str(donor.port)]}))
    candidate.plist_path.write_bytes(plistlib.dumps({"Label": candidate.label}))
    return Config(control, proxy, donor.plist_path, candidate.plist_path, agents, "gui/test", 19880,
                  20.0, 0.01, 1024, proxy_pid=42)


def _offline_rollout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, donor: Generation, candidate: Generation,
    *, on_models: Callable[[], None] | None = None, on_public_candidate: Callable[[], None] | None = None,
) -> tuple[rollout_driver.Rollout, Mock, list[str]]:
    _, health = generation_paths(candidate)
    config = _rollout(tmp_path, donor, candidate)
    events: list[str] = []

    def run(argv: Sequence[str], _timeout: float) -> str:
        if argv[0] == "git":
            return "new"
        if argv[:2] == ["launchctl", "bootstrap"]:
            assert b'"phase": "SEALED"' in Path(f"{health}.cutover").read_bytes()
            assert int(config.control_file.read_text()) == donor.port
            events.append("bootstrap")
        return "exit timeout = 300"

    def probe(_rollout: rollout_driver.Rollout, port: int, path: str, *_args: object) -> tuple[object, Identity, bool]:
        if port == config.public_port:
            port = int(config.control_file.read_text())
            if port == candidate.port and on_public_candidate is not None:
                on_public_candidate()
        if path == "/v1/models":
            events.append("ready")
            if on_models is not None:
                on_models()
        return {"ok": True}, (("new", "green") if port == candidate.port else ("old", "blue")), False

    monkeypatch.setattr(rollout_driver.Rollout, "probe", probe)
    signal_proxy = Mock()
    monkeypatch.setattr(rollout_driver.os, "kill", signal_proxy)
    monkeypatch.setenv("BRIDGE_KEY", "local-test")
    monkeypatch.setattr(rollout_driver.time, "time", lambda: NOW)
    opener = Mock(side_effect=AssertionError("rollout opened a socket"))
    return rollout_driver.Rollout(config, run, opener), signal_proxy, events


@pytest.mark.parametrize("scenario", ["sealed", "cooldown-drift", "slow-readiness", "first-v2"])
@pytest.mark.usefixtures("sq_isolation")
def test_rollout_switch_gates_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    donor, candidate = make_donor(tmp_path, True), make_generation(tmp_path, "green")
    cache, health = generation_paths(candidate)
    marker = Path(f"{health}.cutover")
    donor_cache, donor_health = generation_paths(donor)
    if scenario == "first-v2":
        donor_health.unlink()
        monkeypatch.setattr(sq_cutover, "LEGACY_CACHE", str(donor_cache))
        donor = donor._replace(quota_cache_path=None, sq_checkpoint_path=None)
        candidate = candidate._replace(env=((CACHE, str(cache)), (HEALTH, str(health))))
    original = snapshot_files(donor.state)
    clock = FakeClock(0.0)
    if scenario == "slow-readiness":
        monkeypatch.setenv(BUDGET, "10.0")
        monkeypatch.setattr(rollout_driver.time, "monotonic", clock)

    def ready() -> None:
        _ = read_back_candidate(candidate)
        if scenario == "cooldown-drift":
            cache.write_text("{}")
        if scenario == "slow-readiness":
            _ = clock.advance(15.0)

    rollout, signal_proxy, events = _offline_rollout(tmp_path, monkeypatch, donor, candidate, on_models=ready)
    if scenario == "cooldown-drift":
        with pytest.raises(CutoverError, match="cooldowns changed"):
            rollout.switch(donor, candidate)
        signal_proxy.assert_not_called()
        assert int(rollout.config.control_file.read_text()) == donor.port
        assert marker.read_bytes() == b'{"phase":"ROLLED_BACK"}'
    else:
        rollout.switch(donor, candidate)
        signal_proxy.assert_called_once_with(42, signal.SIGHUP)
        assert int(rollout.config.control_file.read_text()) == candidate.port and b'"phase": "CUT"' in marker.read_bytes()
    assert events == ["bootstrap", "ready"]
    assert snapshot_files(donor.state) == original


@pytest.mark.usefixtures("sq_isolation")
def test_rollout_phase_b_rollback_syncs_new_429(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    donor, candidate = make_donor(tmp_path, True), make_generation(tmp_path, "green")
    donor_cache, donor_health = generation_paths(donor)
    cache, health = generation_paths(candidate)
    marker = Path(f"{health}.cutover")
    original = cast(dict[str, object], json.loads(donor_cache.read_text()))
    checkpoint = donor_health.read_bytes()

    def fail_after_publish() -> NoReturn:
        assert rollout.phase == "B" and b'"phase": "CUT"' in marker.read_bytes()
        QuotaCircuitBreakerCache(cache).record_429("fresh@route", ttl_s=600)
        raise RolloutError("injected post-publish fault")

    rollout, signal_proxy, _ = _offline_rollout(tmp_path, monkeypatch, donor, candidate,
                                                on_public_candidate=fail_after_publish)
    with pytest.raises(RolloutError, match="injected post-publish fault"):
        rollout.switch(donor, candidate)
    assert signal_proxy.call_args_list == [((42, signal.SIGHUP), {})] * 2
    assert int(rollout.config.control_file.read_text()) == donor.port
    assert marker.read_bytes() == b'{"phase":"ROLLED_BACK"}'
    assert json.loads(donor_cache.read_text()) == {
        **original, "fresh@route": {"expires_at": NOW + 600, "reason": "429_quota"},
    }
    assert donor_health.read_bytes() == checkpoint


@pytest.mark.usefixtures("sq_isolation")
def test_rollout_readback_uses_candidate_capacity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    donor, candidate = make_donor(tmp_path, True), make_generation(tmp_path, "green")
    _ = prepare_cutover(donor, candidate, now_s=NOW)
    state = read_back_candidate(candidate)
    entry, = state.checkpoint.records
    records = (entry, replace(entry, pair=PairKey("second-ban", "route")))
    store = HealthBundleStore(generation_paths(candidate)[1])
    assert store.save_atomic(replace(state, seq=1, checkpoint=replace(state.checkpoint, records=records))) is CommitStatus.COMMITTED
    monkeypatch.setenv(MAX_PAIRS, "1")
    candidate = candidate._replace(effective=merge_bridge_env(profile="hub", generation_env={MAX_PAIRS: "2"}, common_env=None))
    rollout, _, _ = _offline_rollout(tmp_path, monkeypatch, donor, candidate)
    rollout.switch(donor, candidate)
    assert int(rollout.config.control_file.read_text()) == candidate.port


@pytest.mark.usefixtures("sq_isolation")
def test_prepare_uses_candidate_budget(tmp_path: Path) -> None:
    candidate = make_generation(tmp_path, "green")._replace(env=((BUDGET, "3.5"),))
    assert prepare_cutover(make_donor(tmp_path, True), candidate, now_s=NOW).budget_s == 3.5


@pytest.mark.usefixtures("sq_isolation")
def test_sq_gate_defers_refusal_during_transport_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_SQ_ENABLED", "true")
    runtime = sq_composition.SlidingQuarantineRuntime()
    monkeypatch.setattr(sq_composition, "get_runtime", lambda: runtime)
    monkeypatch.setattr(sq_route_gate, "_evaluate_pairs", Mock(return_value=(False, 17)))
    handler = Mock(path="/v1/chat/completions", _transport_attempt=object())
    route = PostRoute(PostRequestContext(handler, Mock()), {}, "banned", "banned", 6)
    with pytest.raises(SQGateRefusal) as raised:
        _ = sq_route_gate.aggregate_route_allowed(route, route.model_id)
    assert raised.value.status_code == 503 and dict(raised.value.response_headers)["Retry-After"] == "17"
    handler._reject.assert_not_called()
    handler._send.assert_not_called()


def test_storage_stop_joins_started_worker(monkeypatch: pytest.MonkeyPatch, sq_isolation: SqPaths) -> None:
    joined: list[Thread] = []

    class ObservedThread(Thread):
        def join(self, timeout: float | None = None) -> None:
            super().join(timeout)
            joined.append(self)

    monkeypatch.setattr(sq_storage_worker, "Thread", ObservedThread)
    assert StorageWorker[int](lambda _: True).stop(0) and not joined
    worker = StorageWorker[int](lambda _: True)
    worker.start()
    assert worker.stop(5)
    thread, = joined
    assert thread.name == "sq-storage-worker" and not thread.is_alive()


def test_bundle_new_epoch_accepts_new_boot_and_zero_seq(tmp_path: Path) -> None:
    store = HealthBundleStore(tmp_path / "health.v2.json")
    old = BundleState("hub", "blue", 7, "old", 9, CheckpointEnvelope("old", 7, NOW, ()), {}, {}, 6)
    new = replace(old, epoch=8, boot_id="new", seq=0, checkpoint=CheckpointEnvelope("new", 8, NOW, ()))
    assert store.save_atomic(old) is CommitStatus.COMMITTED
    assert store.save_atomic(new) is CommitStatus.COMMITTED
    assert HealthBundleStore(store.path).load(NOW) == store.sealed(new)


def test_quota_unchanged_signature_skips_file_reads(monkeypatch: pytest.MonkeyPatch, sq_isolation: SqPaths) -> None:
    path = sq_isolation.quota_cache
    path.write_text(json.dumps({"limited": {"expires_at": BAN_UNTIL, "reason": "429_quota"}}))
    monkeypatch.setattr(time, "time", lambda: NOW)
    with patch.object(sq_cache_lock, "open_regular", wraps=sq_cache_lock.open_regular) as opened:
        quota = QuotaCircuitBreakerCache(path)
        opened.assert_called_once_with(path, os.O_RDONLY)
        opened.reset_mock()
        assert quota.is_blocked("limited") and quota.read_active(NOW)["limited"]["expires_at"] == BAN_UNTIL
        opened.assert_not_called()


def test_cache_replace_failure_removes_staged_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "mirror"
    cache_dir.mkdir()
    cache = cache_dir / "cache.json"
    cache.write_text("{}")
    mirror = LockedCacheMirror(cache)

    def refuse_replace(source: Path, destination: Path) -> None:
        assert source.parent == cache_dir and source != cache and source.is_file() and destination == cache
        raise OSError(errno.EIO, "injected cache replace failure")

    monkeypatch.setattr(os, "replace", refuse_replace)
    delta = CacheProjectionDelta("banned@route", "set", BAN_UNTIL, "boot", 7, 1)
    with pytest.raises(OSError, match="injected cache replace failure"):
        _ = mirror.apply_deltas((delta,), NOW)
    assert cache.read_text() == "{}" and set(cache_dir.iterdir()) == {cache, mirror.lock_path}


def test_lifecycle_repeated_start_keeps_drain_event(sq_isolation: SqPaths, sq_runtimes: list[Stoppable]) -> None:
    runtime = SlidingQuarantineRuntime(cache_path=sq_isolation.quota_cache, checkpoint_path=sq_isolation.checkpoint)
    sq_runtimes.append(runtime)
    drain = Event()
    runtime.lifecycle.start(NOW, drain_event=drain)
    runtime.lifecycle.start(NOW, drain_event=None)
    assert runtime.lifecycle.drain_event is drain
    drain.set()
    assert runtime.lifecycle.cancelled()
