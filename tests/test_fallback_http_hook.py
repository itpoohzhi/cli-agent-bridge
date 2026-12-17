"""F-015/F-016: kill-switch, устойчивость к битому конфигу и кэш каталога хука."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import core.fallback_http_hook as hook  # noqa: E402

VALID = """\
chains:
  alias-x:
    declared_context_window: 1000
    candidates:
      - model: m1
        cost_class: subscription
        context_window: 1000
      - model: m2
        cost_class: subscription
        context_window: 1000
"""


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_MODEL_FALLBACK_ENABLED", raising=False)
    hook._CACHE.clear()


def _dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> Path:
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setenv("BRIDGE_FALLBACK_CHAINS_PATH", str(tmp_path))
    return tmp_path


def _forbid_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Any:
        raise AssertionError("_catalog must not be called when the kill-switch is off")

    monkeypatch.setattr(hook, "_catalog", boom)


@pytest.mark.parametrize("value", [None, "false", "0", ""])
def test_dispatch_is_inert_when_disabled(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is not None:
        monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", value)
    _forbid_catalog(monkeypatch)
    host = SimpleNamespace(_auth_ok=lambda handler: pytest.fail("auth must not be touched"))
    assert hook.dispatch(object(), {"model": "alias-x"}, host, lambda *a: None) is False


def test_append_models_returns_cards_untouched_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_catalog(monkeypatch)
    cards = [{"id": "m1"}]
    assert hook.append_models(cards) is cards


def test_append_models_lists_alias_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dir(tmp_path, monkeypatch, VALID)
    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    ids = [c["id"] for c in hook.append_models([{"id": "m1"}])]
    assert ids == ["m1", "alias-x"]
    assert hook.append_models([{"id": "m1"}], ("provider",)) == [{"id": "m1"}]


@pytest.mark.parametrize("text", [
    "chains: [unterminated\n", "chains:\n  a: {}\n", "- x\n",
    VALID.replace("declared_context_window: 1000", "declared_context_window: 1001"),
])
def test_broken_config_yields_empty_catalog_and_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, caplog: pytest.LogCaptureFixture
) -> None:
    _dir(tmp_path, monkeypatch, text)
    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    with caplog.at_level("WARNING"):
        catalog = hook._catalog()
    assert dict(catalog.chains) == {}
    assert "invalid" in caplog.text
    cards = [{"id": "m1"}]
    assert hook.append_models(cards) == cards
    assert hook.dispatch(object(), {"model": "alias-x"}, object(), lambda *a: None) is False


def test_broken_env_does_not_break_the_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dir(tmp_path, monkeypatch, VALID)
    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_FALLBACK_MAX_HOPS", "not-a-number")
    assert dict(hook._catalog().chains) == {}


def test_catalog_is_cached_and_reloaded_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dir(tmp_path, monkeypatch, VALID)
    calls: list[object] = []
    real = hook.load_chains
    monkeypatch.setattr(hook, "load_chains", lambda *a, **k: calls.append(a) or real(*a, **k))
    first = hook._catalog()
    assert hook._catalog() is first and len(calls) == 1
    path = tmp_path / "c.yaml"
    path.write_text(VALID.replace("alias-x", "alias-y"), encoding="utf-8")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000))
    assert "alias-y" in hook._catalog().chains and len(calls) == 2
    monkeypatch.setenv("BRIDGE_FALLBACK_MAX_HOPS", "2")
    assert hook._catalog().max_hops == 2 and len(calls) == 3


def test_import_and_default_catalog_work_without_pyyaml(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.model_fallback_chain as module

    monkeypatch.setattr(module, "yaml", None)
    monkeypatch.delenv("BRIDGE_FALLBACK_CHAINS_PATH", raising=False)
    assert len(hook._catalog().chains) >= 1


def _fake_adapter(adapter_id: str, owned_by: str = "p1", enabled: bool = True, has_handle: bool = True) -> Any:
    attrs: dict[str, Any] = {
        "id": adapter_id,
        "owned_by": owned_by,
        "config": {"enabled": enabled},
        "limits": SimpleNamespace(read_queue_max_entries=8, poll_interval_s=0.01, max_body_bytes=65536),
    }
    if has_handle:
        attrs["handle"] = lambda **kw: None
    return SimpleNamespace(**attrs)


def test_select_route_prefers_live_failover_and_merges_route_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.fallback_route_select import select_fallback_route

    monkeypatch.setenv("BRIDGE_ROUTING_WEIGHTS_ENABLED", "false")
    primary = _fake_adapter("neuralwatt", owned_by="nw")
    reserve = _fake_adapter("opencode-go", owned_by="og")
    backends = SimpleNamespace(
        adapter_for_model=lambda m: primary if m == "deepseek-v4.1-flash" else None,
        get=lambda bid: {"neuralwatt": primary, "opencode-go": reserve}.get(bid),
    )
    statuses = {
        ("deepseek-v4.1-flash", "neuralwatt"): {"is_penalized": True, "remaining_cooldown": 90.0},
        ("deepseek-v4.1-flash", "opencode-go"): {"is_penalized": False, "remaining_cooldown": 0.0},
    }
    host = SimpleNamespace(
        BACKENDS=backends,
        PROVIDER_SCOPES={},
        INTERNAL_MODEL_IDS=set(),
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda m: False),
        _PENALTY_TRACKER=SimpleNamespace(
            get_model_status=lambda m, transport=None: statuses[(m, transport)]
        ),
        _quarantine_denial=lambda m, s: None,
        FLEET={"models": {"deepseek-v4.1-flash": {
            "backend": "neuralwatt",
            "routing": {"routes": [
                {"backend": "neuralwatt", "weight": 100, "priority": 5, "max_tokens": 393216},
                {"backend": "opencode-go", "weight": 0, "priority": 10,
                 "upstream_model": "deepseek-alt", "max_tokens": 65536, "params": {"top_p": 0.9}},
            ]},
        }}},
    )
    handler = SimpleNamespace(headers={})
    selected = select_fallback_route(host, handler, {"model": "deepseek-v4.1-flash"}, None)
    assert selected.adapter is reserve
    assert selected.is_primary is False
    assert selected.model_entry["upstream_model"] == "deepseek-alt"
    assert selected.model_entry["max_tokens"] == 65536
    assert selected.model_entry["params"] == {"top_p": 0.9}


def test_select_route_raises_typed_skip_on_notes_blocked_and_penalized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.fallback_route_select import select_fallback_route
    from core.quota_fallback_dispatch import CandidateSkippedError

    monkeypatch.setenv("BRIDGE_ROUTING_WEIGHTS_ENABLED", "false")
    primary = _fake_adapter("primary")
    reserve = _fake_adapter("reserve")
    backends = SimpleNamespace(
        adapter_for_model=lambda m: primary,
        get=lambda bid: {"primary": primary, "reserve": reserve}.get(bid),
    )
    host = SimpleNamespace(
        BACKENDS=backends,
        PROVIDER_SCOPES={},
        INTERNAL_MODEL_IDS=set(),
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda m: True),
        _PENALTY_TRACKER=SimpleNamespace(
            get_model_status=lambda m, transport=None: {
                "is_penalized": True,
                "remaining_cooldown": 60.0 if transport == "primary" else 22.5,
            }
        ),
        _quarantine_denial=lambda m, s: None,
        FLEET={"models": {"m1": {"backend": "primary", "routing": {"routes": [
            {"backend": "primary", "weight": 100, "priority": 5},
            {"backend": "reserve", "weight": 0, "priority": 10},
        ]}}}},
    )
    with pytest.raises(CandidateSkippedError) as notes_exc:
        select_fallback_route(host, SimpleNamespace(headers={}), {"model": "m1"}, None)
    assert notes_exc.value.reason == "notes_blocked"

    with pytest.raises(CandidateSkippedError) as pen_exc:
        select_fallback_route(
            host, SimpleNamespace(headers={"X-Bypass-Model-Filter": "1"}), {"model": "m1"}, None
        )
    assert pen_exc.value.reason == "penalized"
    assert pen_exc.value.retry_after_s == pytest.approx(22.5)


def test_select_route_checks_scope_and_no_http_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.fallback_route_select import select_fallback_route
    from core.quota_fallback_dispatch import CandidateSkippedError

    monkeypatch.setenv("BRIDGE_ROUTING_WEIGHTS_ENABLED", "false")
    out_of_scope = _fake_adapter("p1", owned_by="other")
    in_scope = _fake_adapter("p2", owned_by="wanted")
    disabled = _fake_adapter("p3", owned_by="wanted", enabled=False)
    no_http = _fake_adapter("p4", owned_by="wanted", has_handle=False)
    host = SimpleNamespace(
        BACKENDS=SimpleNamespace(
            adapter_for_model=lambda m: out_of_scope,
            get=lambda bid: {"p1": out_of_scope, "p2": in_scope, "p3": disabled, "p4": no_http}.get(bid),
        ),
        PROVIDER_SCOPES={"sc": "wanted"},
        INTERNAL_MODEL_IDS=set(),
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda m: False),
        _PENALTY_TRACKER=SimpleNamespace(get_model_status=lambda m: {"is_penalized": False}),
        _quarantine_denial=lambda m, s: None,
        FLEET={"models": {"m1": {"backend": "p1", "routing": {"routes": [
            {"backend": "p1", "weight": 100, "priority": 1},
            {"backend": "p2", "weight": 0, "priority": 5},
        ]}}}},
    )
    selected = select_fallback_route(host, SimpleNamespace(headers={}), {"model": "m1"}, "sc")
    assert selected.adapter is in_scope

    host.FLEET["models"]["m1"]["routing"]["routes"] = [{"backend": "p1", "weight": 100, "priority": 1}]
    with pytest.raises(PermissionError, match="provider scope"):
        select_fallback_route(host, SimpleNamespace(headers={}), {"model": "m1"}, "sc")

    host.BACKENDS = SimpleNamespace(
        adapter_for_model=lambda m: disabled,
        get=lambda bid: {"p3": disabled, "p4": no_http}.get(bid),
    )
    host.FLEET["models"]["m1"]["routing"]["routes"] = [
        {"backend": "p3", "weight": 100, "priority": 1},
        {"backend": "p4", "weight": 0, "priority": 2},
    ]
    with pytest.raises(CandidateSkippedError) as no_http_exc:
        select_fallback_route(host, SimpleNamespace(headers={}), {"model": "m1"}, None)
    assert no_http_exc.value.reason == "no_http_transport"
