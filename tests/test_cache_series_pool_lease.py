import json
from types import SimpleNamespace

import pytest

from core import passthrough_pool_lease as ppl
from core import session_affinity as sa
from core.subscription_pool_client import LeaseAcquisition


@pytest.fixture(autouse=True)
def _lease_env(tmp_path, monkeypatch):
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("BRIDGE_HUB_DYNAMIC_CONFIG", str(cfg))
    monkeypatch.setenv("BRIDGE_SESSION_AFFINITY_SALT", "x" * 32)
    monkeypatch.delenv("BRIDGE_STABLE_SESSION_AFFINITY_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_PASSTHROUGH_CANONICAL_AFFINITY_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_CACHE_SERIES_AFFINITY_ENABLED", raising=False)
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_VENDORS", "opencode-go")
    monkeypatch.setattr(sa, "_SALT", None)


def _body(pck=None):
    data = {"model": "deepseek-v4.1-flash"}
    if pck is not None:
        data["prompt_cache_key"] = pck
    return json.dumps(data).encode("utf-8")


def _headers(chat="chat-aaaa", sub="sub-1"):
    return {
        "authorization": "Bearer a",
        "x-dsh-chat-id": chat,
        "x-subagent-id": sub,
    }


def _install_fake(monkeypatch, captured):
    def acquire(self, **kwargs):
        captured.append(kwargs)
        return LeaseAcquisition(
            lease_id="lease-1",
            slot_id="sub2",
            vendor_id="opencode-go",
            account_id="sub2",
            model_id="deepseek-v4.1-flash",
            session_id=str(kwargs.get("session_id")),
            revision=1,
            egress_profile_id="direct",
            expires_at="2099-01-01T00:00:00+00:00",
            secret_value="oc_sk_canary_secret_123456",
        )

    monkeypatch.setattr(ppl.SubscriptionPoolClient, "acquire_lease", acquire)
    monkeypatch.setattr(
        ppl.SubscriptionPoolClient,
        "report_outcome",
        lambda self, *args, **kwargs: True,
    )


def test_lease_session_matches_effective_series_flag_on(monkeypatch):
    monkeypatch.setenv("BRIDGE_CACHE_SERIES_AFFINITY_ENABLED", "1")
    captured = []
    _install_fake(monkeypatch, captured)

    body = _body(pck="series-a")
    headers = _headers(chat="chat-aaaa", sub="sub-1")
    adapter = SimpleNamespace(
        id="opencode-go",
        name="opencode-go",
        config={
            "id": "opencode-go",
            "timeout_s": 180,
            "per_request_headers": {
                "x-opencode-session": "{session_affinity}"
            },
        },
    )
    exchange = SimpleNamespace(
        request={"model": "deepseek-v4.1-flash"},
        headers=headers,
        raw_body=body,
        sink=SimpleNamespace(
            _handler=SimpleNamespace(_telemetry_meta=lambda **_: None)
        ),
    )

    attempt = ppl.acquire_attempt_lease(adapter, exchange)

    assert captured[0]["session_id"] == sa.session_affinity(
        body, headers, "opencode-go"
    )
    attempt.close()


def test_lease_series_stable_across_chat_but_isolated_by_subagent(monkeypatch):
    monkeypatch.setenv("BRIDGE_CACHE_SERIES_AFFINITY_ENABLED", "1")
    captured = []
    _install_fake(monkeypatch, captured)

    cases = [
        ("series-a", "chat-aaaa", "sub-a"),
        ("series-a", "chat-bbbb", "sub-a"),
        ("series-a", "chat-aaaa", "sub-b"),
        ("series-b", "chat-aaaa", "sub-a"),
    ]
    ids = []
    for pck, chat, sub in cases:
        body = _body(pck=pck)
        headers = _headers(chat=chat, sub=sub)
        adapter = SimpleNamespace(
            id="opencode-go",
            name="opencode-go",
            config={
                "id": "opencode-go",
                "timeout_s": 180,
                "per_request_headers": {
                    "x-opencode-session": "{session_affinity}"
                },
            },
        )
        exchange = SimpleNamespace(
            request={"model": "deepseek-v4.1-flash"},
            headers=headers,
            raw_body=body,
            sink=SimpleNamespace(
                _handler=SimpleNamespace(_telemetry_meta=lambda **_: None)
            ),
        )

        attempt = ppl.acquire_attempt_lease(adapter, exchange)
        ids.append(captured[-1]["session_id"])
        attempt.close()

    assert ids[0] == ids[1]
    assert ids[0] != ids[2]
    assert ids[0] != ids[3]


def test_lease_keeps_legacy_session_when_flag_off(monkeypatch):
    monkeypatch.setenv("BRIDGE_PASSTHROUGH_CANONICAL_AFFINITY_ENABLED", "1")
    captured = []
    _install_fake(monkeypatch, captured)

    body = _body(pck="series-a")
    headers = _headers(chat="chat-aaaa", sub="skeptic-r1-3")
    adapter = SimpleNamespace(
        id="opencode-go",
        name="opencode-go",
        config={
            "id": "opencode-go",
            "timeout_s": 180,
            "per_request_headers": {
                "x-opencode-session": "{session_affinity}"
            },
        },
    )
    exchange = SimpleNamespace(
        request={"model": "deepseek-v4.1-flash"},
        headers=headers,
        raw_body=body,
        sink=SimpleNamespace(
            _handler=SimpleNamespace(_telemetry_meta=lambda **_: None)
        ),
    )

    attempt = ppl.acquire_attempt_lease(adapter, exchange)

    assert captured[0]["session_id"] == "skeptic-r1-3"
    attempt.close()
