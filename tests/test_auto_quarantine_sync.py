"""Регрессии короткого TTL, зеркала карантина и единой probe-пары."""
import json
import sys
from pathlib import Path

import pytest

from core.quota_classifier import QuotaRules, classify_429
from test_quarantine_v2_bridge import _make_tracker


@pytest.mark.parametrize("retry", ["0", "1"])
def test_synthetic_retry_uses_configured_default(retry: str) -> None:
    rules = QuotaRules.from_config(env={"BRIDGE_QUOTA_COOLDOWN_DEFAULT_S": "123"})
    assert classify_429({"Retry-After": retry}, b"usage_limit_reached", rules).reset_s == 123


def test_route_and_preflight_share_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(tmp_path / "quota.json"))
    tracker, clock = _make_tracker(tmp_path, resolver=lambda _: "claude-p")
    tracker.record_start_failure("m", "quota", 120, transport="claude-p-bridge-http")
    assert tracker.get_model_status("m")["state"] == "QUARANTINE"
    cache_path = tmp_path / "quota.json"
    entry = json.loads(cache_path.read_text())["m@claude-p"]
    assert entry["expires_at"] - clock[0] == pytest.approx(120)
    cache_path.unlink()
    tracker.get_model_status("m")
    assert "m@claude-p" in json.loads(cache_path.read_text())
    clock[0] += 121
    tracker.tick_now()
    status = tracker.get_model_status("m")
    assert tracker.allow_probe_if_reserved("m", status, request_id="probe")
    tracker.record_start_failure("m", "quota", 120, transport="claude-p-bridge-http", request_id="probe")
    assert tracker.get_model_status("m")["state"] == "QUARANTINE"
    assert tracker.resolve_pair_key("m|claude-p-bridge-http") == "m|claude-p"


def test_legacy_cache_ttl_and_canonical_mirror() -> None:
    from types import SimpleNamespace

    from core.route_attempts import RouteRefusal
    from core.route_cb_legacy import apply_quota_429

    calls: list[tuple[str, float]] = []

    class Cache:
        def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
            calls.append((model_id, ttl_s))

    result = apply_quota_429(
        RouteRefusal(429, (), b"quota"), SimpleNamespace(reset_s=1, reason="quota"),
        SimpleNamespace(_QUOTA_CB_CACHE=Cache()), "claude-p-bridge-http",
    )
    assert calls == [("claude-p-bridge-http", 60), ("claude-p", 60)]
    assert ("Retry-After", "60") in result.response_headers


def test_mirror_injected_cache_and_shadow(tmp_path: Path) -> None:
    from core.quarantine_cache_sync import mirror_quarantine

    calls: list[tuple[str, float]] = []

    class Cache:
        def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
            calls.append((model_id, ttl_s))

    record = {"state": "QUARANTINE", "quarantine_until": 200.0}
    mirror_quarantine("m|custom-bridge-http", record, 100, "shadow", Cache())
    mirror_quarantine("m|custom-bridge-http", record, 201, "enforcing", Cache())
    assert calls == []
    mirror_quarantine("m|custom-bridge-http", record, 100, "enforcing", Cache())
    assert calls == [("m@custom", 100)]


def test_mirror_file_without_importing_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.quarantine_cache_sync import mirror_quarantine

    path = tmp_path / "quota.json"
    path.write_text(json.dumps({
        "live": {"expires_at": 300, "reason": "existing"},
        "expired": {"expires_at": 100, "reason": "old"},
    }))
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    monkeypatch.delitem(sys.modules, "server", raising=False)
    record = {"state": "QUARANTINE", "quarantine_until": 200.0}

    mirror_quarantine("m|custom-bridge-http", record, 100, "enforcing")

    assert "server" not in sys.modules
    assert json.loads(path.read_text()) == {
        "live": {"expires_at": 300, "reason": "existing"},
        "m@custom": {"expires_at": 200, "reason": "quarantine_v2"},
    }
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.iterdir()) == [path]
