"""Откат по kill-switch, отказобезопасная перезагрузка политики и кэш отзыва слотов."""

from collections.abc import Callable
from dataclasses import astuple
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from core import bridge_revocation_cache as revocation, passthrough_pool_lease as pool
from core.bridge_revocation_cache import (
    BridgeRevocationCache, PoolResilienceRuntime, RevocationEntry, failover_runtime_from_config,
)
from core.failover_config import FailoverConfigError, RevocationCacheConfig, load_failover_config
from core.pool_presend_refusal import PoolCapacityRefusal
from core.pool_wait_queue import PoolWaitQueue
from core.subscription_pool_client import LeaseAcquisition, PoolLeaseUnavailableError

CONFIG_ENV = "BRIDGE_POOL_FAILOVER_CONFIG"
DEFAULT_CONFIG = Path(__file__).parents[1] / "config" / "pool_failover.yaml"
MODEL = "claude-haiku-5-5"
SHORTAGE = "no free slot"
LEASE = LeaseAcquisition(
    "lease", "slot", "opencode-go", "account", MODEL, "session", 1, "direct",
    "2099-01-01T00:00:00Z", "fake-secret",
)


@pytest.fixture(autouse=True)
def fresh_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Каждый тест читает политику по умолчанию своим загрузчиком."""
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    monkeypatch.setattr(revocation, "_LOADER", revocation._RuntimeLoader())


@pytest.fixture
def policy_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "pool_failover.yaml"
    path.write_bytes(DEFAULT_CONFIG.read_bytes())
    monkeypatch.setenv(CONFIG_ENV, str(path))
    return path


@pytest.fixture
def pool_client(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Клиент пула без сокета; по умолчанию свободных слотов нет."""
    client = Mock()
    client.acquire_lease.side_effect = PoolLeaseUnavailableError(SHORTAGE)
    monkeypatch.setattr(pool, "SubscriptionPoolClient", Mock(return_value=client))
    monkeypatch.setattr(pool, "pool_lease_enabled", lambda: True)
    monkeypatch.setattr(pool, "pool_vendors", lambda: frozenset({"opencode-go"}))
    monkeypatch.setattr(pool, "pool_fallback_mode", lambda: "fail_closed")
    return client


@pytest.fixture
def no_queue(monkeypatch: pytest.MonkeyPatch) -> Mock:
    wait = Mock(side_effect=AssertionError("queue must stay unused"))
    monkeypatch.setattr(PoolWaitQueue, "wait_for_slot", wait)
    return wait


def _edit(path: Path, section: str, change: Callable[[dict[str, Any]], object]) -> None:
    """Изменить секцию по пути через точку; пустой путь — корень документа."""
    document: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    target = document
    for key in filter(None, section.split(".")):
        target = target[key]
    _ = change(target)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")


def _update(path: Path, section: str, values: dict[str, Any]) -> None:
    _edit(path, section, lambda target: target.update(values))


def _set_flag(path: Path, name: str, enabled: bool) -> None:
    _update(path, "flags", {name: enabled})


def _run_attempt() -> tuple[SimpleNamespace, SimpleNamespace, Mock]:
    adapter = SimpleNamespace(config={"id": "opencode-go-test"}, host="upstream", _fail=Mock())
    sink = SimpleNamespace(client_gone=lambda: False, accepts_presend_errors=True)
    exchange = SimpleNamespace(request={"model": MODEL}, headers={"X-Pool-Purpose": "USER"}, sink=sink)
    invoke = Mock()
    pool.run_pool_attempt(adapter, exchange, invoke, Mock(), Mock(return_value=("model", "request")))
    return adapter, exchange, invoke


def _assert_legacy_refusal() -> None:
    adapter, exchange, invoke = _run_attempt()
    adapter._fail.assert_called_once_with(
        exchange.sink, 503, "route_unavailable", "subscription pool lease unavailable",
        model="model", request_id="request",
    )
    invoke.assert_not_called()


def _runtime() -> PoolResilienceRuntime:
    runtime = failover_runtime_from_config()
    assert runtime is not None
    return runtime


def _cache(limit: int = 8, ttl_s: float = 10.0) -> BridgeRevocationCache:
    return BridgeRevocationCache(RevocationCacheConfig(cooldown_ttl_s=ttl_s, tombstone_max_entries=limit))


def test_default_policy_keeps_legacy_503_without_queue(pool_client: Mock, no_queue: Mock) -> None:
    assert astuple(_runtime().config.flags) == (False,) * 5
    _assert_legacy_refusal()
    pool_client.acquire_lease.assert_called_once()
    no_queue.assert_not_called()


def test_default_policy_keeps_static_fallback(pool_client: Mock, no_queue: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pool, "pool_fallback_mode", lambda: "static_fallback")
    adapter, _, invoke = _run_attempt()
    invoke.assert_called_once()
    assert invoke.call_args.args[0] is adapter
    adapter._fail.assert_not_called()
    pool_client.acquire_lease.assert_called_once()
    no_queue.assert_not_called()


def test_kill_switch_restores_legacy_503_without_restart(policy_file: Path, pool_client: Mock, no_queue: Mock) -> None:
    _set_flag(policy_file, "m1_presend_failover_enabled", True)
    with pytest.raises(PoolCapacityRefusal):
        _ = _run_attempt()
    _set_flag(policy_file, "m1_presend_failover_enabled", False)
    _assert_legacy_refusal()
    assert pool_client.acquire_lease.call_count == 2
    no_queue.assert_not_called()


def _break_syntax(path: Path) -> None:
    path.write_text("flags: [unclosed", encoding="utf-8")


def _drop_required_key(path: Path) -> None:
    _edit(path, "revocation_cache", lambda target: target.pop("cooldown_ttl_s"))


def _underfund_next_hop(path: Path) -> None:
    # Минимум равен min_attempt_budget_s (4.0) плюс 1.0 с.
    _update(path, "budgets", {"split_reserve_next_hop_s": 4.99})


@pytest.mark.parametrize("corrupt", [_break_syntax, _drop_required_key, _underfund_next_hop, Path.unlink])
def test_rejected_policy_disables_features_but_not_traffic(
    corrupt: Callable[[Path], None], policy_file: Path, pool_client: Mock, no_queue: Mock
) -> None:
    for flag in ("m1_presend_failover_enabled", "m2_queue_enabled"):
        _set_flag(policy_file, flag, True)
    assert _runtime().config.flags.m2_queue_enabled
    corrupt(policy_file)
    assert failover_runtime_from_config() is None

    _assert_legacy_refusal()
    no_queue.assert_not_called()

    pool_client.acquire_lease.side_effect = None
    pool_client.acquire_lease.return_value = LEASE
    adapter, _, invoke = _run_attempt()
    invoke.assert_called_once()
    assert invoke.call_args.args[0].config["_leased_slot_id"] == LEASE.slot_id
    adapter._fail.assert_not_called()
    pool_client.report_outcome.assert_called_once()


def _accumulate(runtime: PoolResilienceRuntime) -> None:
    for _ in range(runtime.config.hysteresis.min_completions):
        runtime.queue.record_completion(MODEL, runtime.config.hysteresis.trip_s_eff_gt_s + 1.0)
    runtime.revocations.record_hard_block("slot", "http_401")
    assert runtime.queue.tripped


def _assert_state_kept(before: PoolResilienceRuntime, after: PoolResilienceRuntime) -> None:
    assert after is not before
    assert after.queue is before.queue and after.queue.tripped
    assert after.revocations is before.revocations and after.revocations.is_revoked("slot")


def test_reload_of_unrelated_section_keeps_accumulated_state(policy_file: Path) -> None:
    before = _runtime()
    _accumulate(before)
    assert failover_runtime_from_config() is before
    _set_flag(policy_file, "m1_presend_failover_enabled", True)
    after = _runtime()
    assert after.config.flags.m1_presend_failover_enabled
    _assert_state_kept(before, after)


def test_repaired_policy_recovers_state_from_last_good_runtime(policy_file: Path) -> None:
    before = _runtime()
    _accumulate(before)
    _break_syntax(policy_file)
    assert failover_runtime_from_config() is None
    policy_file.write_bytes(DEFAULT_CONFIG.read_bytes())
    _assert_state_kept(before, _runtime())


@pytest.mark.parametrize(("section", "name"), [
    ("flags", "m0_shadow_enabled"), ("flags", "m3_stale_grace_enabled"),
    ("flags", "m4_break_glass_enabled"), ("break_glass", "enabled"),
])
def test_unwired_control_rejects_whole_policy(policy_file: Path, section: str, name: str) -> None:
    assert not load_failover_config().break_glass.enabled  # штатный конфиг со всеми false
    _update(policy_file, section, {name: True})
    with pytest.raises(FailoverConfigError, match=f"{section}.{name}=true"):
        _ = load_failover_config()


def test_integer_yaml_literals_load_as_float(policy_file: Path) -> None:
    _update(policy_file, "queue_classes.A", {"wait_cap_s": 5})
    _update(policy_file, "revocation_cache", {"cooldown_ttl_s": 300})
    _update(policy_file, "budgets", {"disconnect_poll_s": 1})
    config = load_failover_config()
    budgets, cache = config.budgets, config.revocation_cache
    values = (config.queue_classes["A"].wait_cap_s, cache.cooldown_ttl_s, budgets.disconnect_poll_s)
    assert values == (5.0, 300.0, 1.0) and {type(value) for value in values} == {float}


@pytest.mark.parametrize(("section", "values", "message"), [
    ("queue_classes.A", {"wait_cap_s": True}, "wait_cap_s must be <class 'float'>"),
    ("queue_classes.A", {"wait_cap_s": float("nan")}, "wait_cap_s must be finite"),
    ("queue_classes.A", {"wait_cap_s": float("inf")}, "wait_cap_s must be finite"),
    ("", {"extra": {}}, "Unknown keys in Failover config: extra"),
    ("budgets", {"extra": 1}, "Unknown keys in budgets: extra"),
    ("queue_classes", {"D": {}}, "Unknown keys in queue_classes: D"),
    ("queue_classes.A", {"extra": 1}, "Unknown keys in queue_classes.A: extra"),
    ("queue_classes.A", {"max_depth": 0}, "max_depth must be positive"),
    ("queue_classes.A", {"max_depth": 2048}, "max_depth must be <= 1024"),
    ("queue_classes.A", {"max_depth": 10**20}, "max_depth must be <= 1024"),
    ("queue_classes.B", {"models": ["Claude-Haiku-5-5"]}, "overlaps another queue class"),
    ("queue_classes.B", {"models": [f"{MODEL}-high"]}, f"overlaps another queue class: {MODEL}-high"),
    ("hysteresis", {"ema_alpha": 0}, "ema_alpha must be in"),
    ("hysteresis", {"restore_s_eff_le_s": 6.0, "trip_s_eff_gt_s": 6.0}, "must be below trip_s_eff_gt_s"),
    ("overflow", {"openkodo_deepseek_reserve": 6, "openkodo_overflow_budget": 5}, "must cover openkodo_deepseek"),
    ("budgets", {"disconnect_poll_s": 0}, "disconnect_poll_s must be positive"),
    ("budgets", {"disconnect_poll_s": -1}, "disconnect_poll_s must be positive"),
    ("budgets", {"disconnect_poll_s": 6.0}, "disconnect_poll_s must be <= 5.0"),
    ("queue_classes.A", {"wait_cap_s": 0.2}, "disconnect_poll_s must not exceed wait_cap_s"),
])
def test_invalid_policy_is_rejected(policy_file: Path, section: str, values: dict[str, Any], message: str) -> None:
    _update(policy_file, section, values)
    with pytest.raises(FailoverConfigError, match=message):
        _ = load_failover_config()


def test_effort_alias_with_single_owner_keeps_class(policy_file: Path) -> None:
    _update(policy_file, "queue_classes.A", {"models": [MODEL, f"{MODEL}-high"]})
    assert PoolWaitQueue(load_failover_config()).classify_model(f"{MODEL}-high") == "A"


def test_reload_rebuilds_queue_only_when_disconnect_poll_changes(policy_file: Path) -> None:
    before = _runtime()
    _set_flag(policy_file, "m1_presend_failover_enabled", True)
    same = _runtime()
    assert same is not before and same.queue is before.queue
    _update(policy_file, "budgets", {"disconnect_poll_s": 0.5})
    after = PoolResilienceRuntime.from_config(load_failover_config(), same)
    assert after.queue is not same.queue and after.queue._disconnect_poll_s == 0.5
    assert after.revocations is same.revocations and after.overflow is same.overflow


def test_cooldown_expires_at_ttl_and_is_purged() -> None:
    cache = _cache(ttl_s=10.0)
    cache.record_cooldown("early", "http_403", now=100.0)
    cache.record_cooldown("late", "http_403", now=105.0)
    cache.record_hard_block("blocked", "http_401", now=100.0)
    assert cache.lookup("early", now=109.999) == RevocationEntry("http_403", 110.0)
    assert not cache.is_revoked("early", now=110.0)
    assert cache.purge_expired(now=109.999) == 0
    assert cache.purge_expired(now=110.0) == 1
    assert set(cache._entries) == {"late", "blocked"}
    assert cache.purge_expired(now=1e9) == 1
    assert cache.is_revoked("blocked", now=1e9)


def test_hard_block_replaces_cooldown_and_is_never_weakened() -> None:
    cache = _cache()
    cache.record_cooldown("slot", "http_403", now=100.0)
    cache.record_hard_block("slot", "http_401", now=101.0)
    cache.record_cooldown("slot", "http_403", now=102.0)
    assert cache.lookup("slot", now=1e9) == RevocationEntry("http_401", None)


def test_full_cache_evicts_cooldowns_before_older_hard_blocks() -> None:
    cache = _cache(limit=4)
    cache.record_hard_block("blocked", "http_401")
    cache.record_cooldown("first", "http_403", now=100.0)
    cache.record_cooldown("second", "http_403", now=101.0)
    cache.record_cooldown("first", "http_403", now=102.0)  # Повтор делает запись самой свежей.
    cache.record_cooldown("third", "http_403", now=103.0)
    cache.record_cooldown("fourth", "http_403", now=104.0)
    assert set(cache._entries) == {"blocked", "first", "third", "fourth"}


def test_cooldown_is_skipped_when_cache_is_full_of_hard_blocks() -> None:
    cache = _cache(limit=2)
    for slot in ("first", "second"):
        cache.record_hard_block(slot, "http_401", now=100.0)
    cache.record_cooldown("third", "http_403", now=101.0)
    for slot in ("first", "second"):
        assert cache.lookup(slot, now=101.0) == RevocationEntry("http_401", None)
    assert cache.lookup("third", now=101.0) is None


@pytest.mark.parametrize("hard", [False, True], ids=["cooldown", "hard-block"])
def test_cache_size_never_exceeds_limit(hard: bool) -> None:
    cache = _cache(limit=3)
    record = cache.record_hard_block if hard else cache.record_cooldown
    for index in range(50):
        record(f"slot-{index}", "reason", now=100.0)
        assert len(cache._entries) == min(index + 1, 3)
    assert set(cache._entries) == {"slot-47", "slot-48", "slot-49"}
