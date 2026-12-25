"""Text-only routes reject images with 400; unavailable routes keep the 503 path."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import ANY, MagicMock

import pytest

from core import passthrough_facade as facade
from core import provider_route_scope


@dataclass(frozen=True)
class _Policy:
    requires_images: bool


@dataclass(frozen=True)
class _Spec:
    backend: str


@dataclass(frozen=True)
class _Route:
    model: dict[str, object]
    model_id: str
    host: MagicMock
    reject: MagicMock


def _run_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    specs: tuple[_Spec, ...],
    text_eligible: bool,
    provider_id: str | None = None,
) -> MagicMock:
    host = MagicMock()
    host.flag_enabled.return_value = True
    reject = MagicMock()
    route = _Route(
        model={"backend": "claude-p", "routing": {"enabled": True}},
        model_id="text-only-model",
        host=host,
        reject=reject,
    )
    scopes: dict[str, tuple[str, ...]] = (
        {} if provider_id is None else {provider_id: (provider_id,)}
    )

    def scope_context(
        _route: object,
    ) -> tuple[str | None, dict[str, tuple[str, ...]], None]:
        return provider_id, scopes, None

    def request_policy(_route: object) -> _Policy:
        return _Policy(requires_images=True)

    def parse_routes(_model: object) -> tuple[_Spec, ...]:
        return specs

    def eligible(_route: object, _spec: object, policy: _Policy) -> bool:
        return text_eligible and not policy.requires_images

    # Подменяется только источник provider_id/scopes: has_scoped_routes,
    # filter_dispatch_routes и scope_routes остаются настоящими.
    monkeypatch.setattr(provider_route_scope, "_route_scope_context", scope_context)
    monkeypatch.setattr(
        facade, "effective_model_routing", lambda _m, _cfg: {"enabled": True}
    )
    monkeypatch.setattr(facade, "_request_policy", request_policy)
    monkeypatch.setattr(facade, "parse_routes", parse_routes)
    monkeypatch.setattr(facade, "_eligible", eligible)

    facade._dispatch(route)
    return reject


def test_dispatch_returns_400_when_in_scope_text_route_eligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reject = _run_dispatch(
        monkeypatch,
        specs=(_Spec(backend="allowed-vendor"),),
        text_eligible=True,
        provider_id="allowed-vendor",
    )

    reject.assert_called_once_with(400, "image_input_not_supported", ANY)


def test_dispatch_returns_503_when_text_route_excluded_by_provider_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reject = _run_dispatch(
        monkeypatch,
        specs=(_Spec(backend="other-vendor"),),
        text_eligible=True,
        provider_id="allowed-vendor",
    )

    reject.assert_called_once()
    assert reject.call_args.args[:2] == (503, "provider_route_unavailable")


def test_dispatch_returns_503_when_no_routes_even_without_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reject = _run_dispatch(
        monkeypatch,
        specs=(_Spec(backend="allowed-vendor"),),
        text_eligible=False,
    )

    reject.assert_called_once_with(503, "route_unavailable", ANY)


def test_dispatch_returns_503_when_all_specs_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reject = _run_dispatch(monkeypatch, specs=(), text_eligible=True)

    reject.assert_called_once_with(503, "route_unavailable", ANY)
