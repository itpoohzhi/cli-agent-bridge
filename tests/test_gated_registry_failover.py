# ruff: noqa: SLF001
# pyright: reportPrivateUsage=false
"""Failover policy lookup must work through GatedRegistry, which is not a Mapping."""

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core import passthrough_facade as pf
from core.gated_registry import GatedRegistry
from core.request_retry_dispatch import RouteRefusal, _key_failover
from core.route_attempts import RouteFailover
from core.route_cb_config import resolve_provider
from core.routing_contract import RouteSpec

BACKEND = "opencode-go-claude"
PERMISSION_BODY = (
    b'{"type":"error","error":'
    b'{"type":"permission_error","message":"Workspace access denied"}}'
)
FORBIDDEN_BODY = (
    b'{"type":"error","error":'
    b'{"type":"internal_model_forbidden","message":"blocked"}}'
)


def _adapter() -> SimpleNamespace:
    config: dict[str, object] = {
        "failover_statuses": [401, 402, 403, 429, 503],
        "failover_error_types": ["permission_error", "authentication_error"],
        "failover_message_markers": ["workspace"],
        "failover_pool": "opencode-go",
        "quota_group": "opencode-go-claude",
        "quota_failover_opt_in": True,
        "api_key_ref": "opencode-go-key",
    }
    return SimpleNamespace(id=BACKEND, config=config)


def _claude_p_adapter() -> SimpleNamespace:
    return SimpleNamespace(id="claude-p", config={"quota_group": "anthropic-claude"})


def _gated_registry() -> GatedRegistry:
    registry = GatedRegistry()
    # register() validates the full SPI, which these stubs do not implement.
    registry._adapters[BACKEND] = cast("Any", _adapter())
    registry._adapters["claude-p"] = cast("Any", _claude_p_adapter())
    return registry


def _spec() -> RouteSpec:
    return RouteSpec(route_id=BACKEND, backend=BACKEND, weight=100, priority=10)


def test_gated_registry_is_not_a_mapping() -> None:
    assert not isinstance(_gated_registry(), Mapping)


@pytest.mark.parametrize("kind", ["gated", "dict"])
def test_backend_config_is_resolved(kind: str) -> None:
    registry: object = (
        _gated_registry()
        if kind == "gated"
        else {BACKEND: _adapter(), "claude-p": _claude_p_adapter()}
    )
    route = cast("Any", SimpleNamespace(host=SimpleNamespace(BACKENDS=registry)))
    spec = _spec()

    failover = pf._route_failover(route, BACKEND)

    assert failover.matches(403, PERMISSION_BODY) is True
    assert failover.matches(403, FORBIDDEN_BODY) is False
    assert failover.quota_group == "opencode-go-claude"
    assert failover.quota_failover_opt_in is True
    assert pf._credential_scope(route, spec) == "opencode-go-key"
    assert resolve_provider(route, spec) == "opencode-go"


@pytest.mark.parametrize("registry", [None, object()], ids=["none", "no-get"])
def test_unusable_registry_falls_back_to_defaults(registry: object) -> None:
    route = cast("Any", SimpleNamespace(host=SimpleNamespace(BACKENDS=registry)))
    spec = _spec()

    assert pf._route_failover(route, BACKEND) == RouteFailover()
    assert pf._credential_scope(route, spec) == "backend:opencode-go-claude"
    assert resolve_provider(route, spec) == BACKEND


def test_key_failover_allows_403_via_gated_registry() -> None:
    route = cast(
        "Any", SimpleNamespace(host=SimpleNamespace(BACKENDS=_gated_registry()))
    )
    headers = (("content-type", "application/json"),)
    refusal = RouteRefusal(403, headers, PERMISSION_BODY)
    forbidden = RouteRefusal(403, headers, FORBIDDEN_BODY)

    assert _key_failover(pf, route, BACKEND, "claude-p", refusal) is True
    assert _key_failover(pf, route, BACKEND, "claude-p", forbidden) is False
