"""Unit and integration tests for recording subscription pool account_id in telemetry."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from core import passthrough_pool_lease as pool
from core.subscription_pool_client import (
    LeaseAcquisition,
    PoolLeaseUnavailableError,
    SubscriptionPoolClient,
)
from core.telemetry_hooks import TelemetryHooksMixin
from core.telemetry_sql import NAMES, make_row
from core.usage_log import row_to_usage_record

CANARY_SECRET = "oc_sk_canary_secret_123456"


def _make_lease(
    *,
    slot_id: str = "sub2",
    account_id: str = "sub2",
    secret_value: str = CANARY_SECRET,
    egress_profile_id: str = "direct",
) -> LeaseAcquisition:
    return LeaseAcquisition(
        lease_id="lease-1",
        slot_id=slot_id,
        vendor_id="opencode-go",
        account_id=account_id,
        model_id="claude-sonnet",
        session_id="sess-1",
        revision=1,
        egress_profile_id=egress_profile_id,
        expires_at="2099-01-01T00:00:00+00:00",
        secret_value=secret_value,
    )


class _WrappedSink:
    """Minimal sink wrapper delegating attribute lookup (like _RecordingSink)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _TelemetrySink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def is_enabled(self) -> bool:
        return True

    def record_request(self, event: dict[str, Any]) -> None:
        self.events.append(event)


class _TestHandler(TelemetryHooksMixin):
    headers: dict[str, str] = {
        "User-Agent": "pytest-agent/1",
        "X-Subagent-Role": "coder",
        "X-Turn-Id": "turn-42",
    }
    command: str = "POST"
    path: str = "/v1/chat/completions"
    client_address: tuple[str, int] = ("127.0.0.1", 55000)

    def _subagent_id(self) -> str | None:
        return "coder-77"


def _make_adapter(extra_config: dict[str, Any] | None = None) -> SimpleNamespace:
    cfg: dict[str, Any] = {"id": "opencode-go-claude", "timeout_s": 180}
    if extra_config:
        cfg.update(extra_config)
    return SimpleNamespace(name="opencode-go-claude", config=cfg)


def _make_exchange(handler: Any, *, wrap_sink: bool = True) -> SimpleNamespace:
    base_sink = SimpleNamespace(_handler=handler)
    sink: Any = _WrappedSink(base_sink) if wrap_sink else base_sink
    return SimpleNamespace(
        request={"model": "claude-sonnet"},
        headers={"x-opencode-session": "sess-1"},
        sink=sink,
    )


def test_acquire_attempt_lease_records_account_id_without_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_VENDORS", "opencode-go")
    lease = _make_lease(slot_id="sub2", account_id="sub2", secret_value=CANARY_SECRET)
    monkeypatch.setattr(SubscriptionPoolClient, "acquire_lease", lambda self, **_: lease)
    monkeypatch.setattr(SubscriptionPoolClient, "report_outcome", lambda self, *a, **kw: True)

    recorded: list[dict[str, Any]] = []
    handler = SimpleNamespace(_telemetry_meta=lambda **fields: recorded.append(fields))
    exchange = _make_exchange(handler, wrap_sink=True)

    attempt = pool.acquire_attempt_lease(_make_adapter(), exchange)
    try:
        assert attempt.lease is lease
        assert recorded == [{"account_id": "sub2"}]
        assert CANARY_SECRET not in json.dumps(recorded)
    finally:
        attempt.close()


def test_end_to_end_usage_record_contains_subscription_account_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_VENDORS", "opencode-go")
    lease = _make_lease(slot_id="sub2", account_id="sub2", secret_value=CANARY_SECRET)
    monkeypatch.setattr(SubscriptionPoolClient, "acquire_lease", lambda self, **_: lease)
    monkeypatch.setattr(SubscriptionPoolClient, "report_outcome", lambda self, *a, **kw: True)

    sink = _TelemetrySink()
    handler = _TestHandler()
    handler.set_telemetry_sink(sink)
    handler._telemetry_begin()
    handler._telemetry_meta(
        backend_id="opencode-go-claude",
        route_mode="passthrough",
        model="claude-sonnet",
        stream=True,
        prompt_tokens=1200,
        completion_tokens=300,
        cached_tokens=400,
        total_tokens=1500,
        usage_present=True,
    )
    exchange = _make_exchange(handler, wrap_sink=True)

    attempt = pool.acquire_attempt_lease(_make_adapter(), exchange)
    try:
        assert attempt.lease is lease
        handler._record_telemetry(status_code=200)
    finally:
        attempt.close()

    assert len(sink.events) == 1
    event = sink.events[0]
    assert event["account_id"] == "sub2"

    row = make_row(event)
    row_map = dict(zip(NAMES, row, strict=True))
    assert row_map["account_id"] == "sub2"

    usage_record = row_to_usage_record(row_map)
    assert usage_record["account_id"] == "sub2"
    assert usage_record["ts"] is not None
    assert usage_record["model"] == "claude-sonnet"
    assert usage_record["subagent_role"] == "coder"
    assert usage_record["subagent_id"] == "coder-77"
    assert usage_record["prompt_tokens"] == 1200
    assert usage_record["completion_tokens"] == 300
    assert usage_record["cached_tokens"] == 400
    assert usage_record["total_tokens"] == 1500

    serialized = json.dumps(usage_record, ensure_ascii=False)
    assert CANARY_SECRET not in serialized
    assert "oc_sk_" not in serialized


def test_disabled_pool_does_not_call_telemetry_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "false")
    called: list[dict[str, Any]] = []
    handler = SimpleNamespace(_telemetry_meta=lambda **fields: called.append(fields))
    exchange = _make_exchange(handler)

    attempt = pool.acquire_attempt_lease(_make_adapter(), exchange)
    try:
        assert attempt.lease is None
        assert called == []
    finally:
        attempt.close()


@pytest.mark.parametrize(
    ("account_id", "slot_id", "secret_value"),
    [
        ("oc_sk_leaked_key_999", "sub2", CANARY_SECRET),
        ("OC_SK_UPPER_KEY_999", "sub2", CANARY_SECRET),
        ("sk-ant-api03-leaked", "sub2", CANARY_SECRET),
        ("Bearer leaked-token", "sub2", CANARY_SECRET),
        ("bearer leaked-token", "sub2", CANARY_SECRET),
        ("custom-raw-secret-val", "sub2", "custom-raw-secret-val"),
        ("   ", "   ", CANARY_SECRET),
    ],
)
def test_secret_like_account_id_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    account_id: str,
    slot_id: str,
    secret_value: str,
) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_VENDORS", "opencode-go")
    lease = _make_lease(slot_id=slot_id, account_id=account_id, secret_value=secret_value)
    monkeypatch.setattr(SubscriptionPoolClient, "acquire_lease", lambda self, **_: lease)
    monkeypatch.setattr(SubscriptionPoolClient, "report_outcome", lambda self, *a, **kw: True)

    called: list[dict[str, Any]] = []
    handler = SimpleNamespace(_telemetry_meta=lambda **fields: called.append(fields))
    exchange = _make_exchange(handler)

    attempt = pool.acquire_attempt_lease(_make_adapter(), exchange)
    try:
        assert attempt.lease is lease
        assert called == []
    finally:
        attempt.close()


def test_telemetry_hook_error_does_not_break_lease_acquisition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_VENDORS", "opencode-go")
    lease = _make_lease(slot_id="sub2", account_id="sub2", secret_value=CANARY_SECRET)
    monkeypatch.setattr(SubscriptionPoolClient, "acquire_lease", lambda self, **_: lease)
    monkeypatch.setattr(SubscriptionPoolClient, "report_outcome", lambda self, *a, **kw: True)

    def _boom(**_fields: Any) -> None:
        raise RuntimeError("telemetry hook broken")

    handler = SimpleNamespace(_telemetry_meta=_boom)
    exchange = _make_exchange(handler)

    attempt = pool.acquire_attempt_lease(_make_adapter(), exchange)
    try:
        assert attempt.lease is lease
        assert attempt.adapter.config["_leased_slot_id"] == "sub2"
    finally:
        attempt.close()


def test_egress_mismatch_does_not_record_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_VENDORS", "opencode-go")
    lease = _make_lease(slot_id="sub2", account_id="sub2", egress_profile_id="profile_b")
    monkeypatch.setattr(SubscriptionPoolClient, "acquire_lease", lambda self, **_: lease)
    monkeypatch.setattr(SubscriptionPoolClient, "report_outcome", lambda self, *a, **kw: True)

    called: list[dict[str, Any]] = []
    handler = SimpleNamespace(_telemetry_meta=lambda **fields: called.append(fields))
    exchange = _make_exchange(handler)

    with pytest.raises(PoolLeaseUnavailableError, match="egress_profile_mismatch"):
        pool.acquire_attempt_lease(_make_adapter({"egress_profile_id": "profile_a"}), exchange)
    assert called == []
