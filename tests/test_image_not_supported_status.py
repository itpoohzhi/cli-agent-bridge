"""Text-only routes reject images with 400; unavailable routes keep the 503 path."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import ANY, MagicMock

import pytest

from core import passthrough_facade as facade


@dataclass(frozen=True)
class _Policy:
    requires_images: bool


@dataclass(frozen=True)
class _Route:
    model: dict[str, object]
    model_id: str
    host: MagicMock
    reject: MagicMock


def _run_dispatch(
    monkeypatch: pytest.MonkeyPatch, *, text_eligible: bool
) -> tuple[MagicMock, MagicMock]:
    host = MagicMock()
    host.flag_enabled.return_value = True
    reject = MagicMock()
    route = _Route(
        model={"backend": "claude-p", "routing": {"enabled": True}},
        model_id="text-only-model",
        host=host,
        reject=reject,
    )
    spec = object()
    filter_routes = MagicMock(return_value=None)

    def request_policy(_route: object) -> _Policy:
        return _Policy(requires_images=True)

    def parse_routes(_model: object) -> tuple[object, ...]:
        return (spec,)

    def eligible(_route: object, _spec: object, policy: _Policy) -> bool:
        return text_eligible and not policy.requires_images

    monkeypatch.setattr(
        facade, "effective_model_routing", lambda _m, _cfg: {"enabled": True}
    )
    monkeypatch.setattr(facade, "_request_policy", request_policy)
    monkeypatch.setattr(facade, "parse_routes", parse_routes)
    monkeypatch.setattr(facade, "_eligible", eligible)
    monkeypatch.setattr(facade, "filter_dispatch_routes", filter_routes)

    facade._dispatch(route)
    return reject, filter_routes


def test_dispatch_returns_400_when_only_text_routes_eligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reject, filter_routes = _run_dispatch(monkeypatch, text_eligible=True)

    reject.assert_called_once_with(400, "image_input_not_supported", ANY)
    filter_routes.assert_not_called()


def test_dispatch_keeps_503_when_no_routes_even_without_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reject, filter_routes = _run_dispatch(monkeypatch, text_eligible=False)

    assert filter_routes.call_count == 1
    assert filter_routes.call_args[0][1] == ()
    reject.assert_not_called()
