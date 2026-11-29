import pytest

from core.route_eligibility import (
    EligibilityFacts,
    EligibilityRequest,
    _agy_anthropic_blocked,
    _policy_allows,
    eligible_routes,
    route_eligible,
)


def _facts(backend_kind=""):
    return EligibilityFacts(
        ready=True,
        circuit_open=False,
        blocked_models=(),
        probe_age_s=1.0,
        max_stale_age_s=60.0,
        env_drift_keys=(),
        backend_kind=backend_kind,
    )


@pytest.mark.parametrize("flag", [None, "false", "0"])
@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-sonnet-5-5"])
@pytest.mark.parametrize("model_key", ["model", "canonical_model_id"])
def test_agy_anthropic_models_require_flag(monkeypatch, flag, model, model_key):
    if flag is None:
        monkeypatch.delenv("BRIDGE_AGY_ANTHROPIC_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BRIDGE_AGY_ANTHROPIC_ENABLED", flag)
    request = {"messages": [], model_key: model}
    assert not route_eligible({"backend": "agy"}, _facts(), request)


@pytest.mark.parametrize(
    ("headers", "expected"),
    [({}, True), ({"X-Exclude-Transports": "agy"}, False)],
)
def test_enabled_agy_routes_unless_excluded(monkeypatch, headers, expected):
    monkeypatch.setenv("BRIDGE_AGY_ANTHROPIC_ENABLED", "true")
    request = {"model": "claude-opus-5-5", "messages": [], "headers": headers}
    assert route_eligible({"backend": "agy"}, _facts(), request) is expected


@pytest.mark.parametrize(
    ("backend", "model"),
    [("agy", "gemini-4-hydrogen"), ("claude-p-bridge-http", "claude-opus-5-5")],
)
def test_unflagged_non_anthropic_routes_remain_eligible(monkeypatch, backend, model):
    monkeypatch.delenv("BRIDGE_AGY_ANTHROPIC_ENABLED", raising=False)
    assert route_eligible({"backend": backend}, _facts(), {"model": model, "messages": []})


def test_disabled_flag_uses_backend_kind(monkeypatch):
    monkeypatch.delenv("BRIDGE_AGY_ANTHROPIC_ENABLED", raising=False)
    request = {"model": "claude-opus-5-5", "messages": []}
    assert not route_eligible({"backend": "renamed-agy"}, _facts("agy"), request)


@pytest.mark.parametrize("bad", [None, 123, "", "   "])
def test_agy_bad_model_id_fails_closed(bad):
    request = EligibilityRequest(bad, None, (), frozenset(), False)
    assert _agy_anthropic_blocked(frozenset({"agy"}), bad) is True
    assert _policy_allows({"backend": "agy"}, _facts(), request) is False


def test_non_agy_bad_model_id_not_blocked():
    assert _agy_anthropic_blocked(frozenset({"claude-p"}), None) is False


@pytest.mark.parametrize("model", ["anthropic/claude-opus-5-5", "models/claude-sonnet-5-5"])
def test_provider_qualified_anthropic_models(model):
    request = EligibilityRequest(model, None, (), frozenset(), False)
    route = {"backend": "agy"}
    assert not _policy_allows(route, _facts(), request, agy_anthropic_enabled=False)
    assert _policy_allows(route, _facts(), request, agy_anthropic_enabled=True)


class _Port:
    def facts(self, _route, _request):
        return _facts()


def test_route_eligible_di_override_without_env(monkeypatch):
    monkeypatch.delenv("BRIDGE_AGY_ANTHROPIC_ENABLED", raising=False)
    route = {"backend": "agy"}
    request = {"model": "claude-opus-5-5", "messages": []}
    assert route_eligible(route, _facts(), request, agy_anthropic_enabled=True) is True
    monkeypatch.setenv("BRIDGE_AGY_ANTHROPIC_ENABLED", "true")
    assert route_eligible(route, _facts(), request, agy_anthropic_enabled=False) is False
    port = _Port()
    assert eligible_routes([route], port, request, agy_anthropic_enabled=False) == ()
    assert eligible_routes([route], port, request, agy_anthropic_enabled=True) == (route,)
