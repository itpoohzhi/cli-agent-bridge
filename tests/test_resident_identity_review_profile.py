"""REQ-P3-002: review_profile forwarding into IdentityInputs (extra > handler > header; allowlist)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import core.resident_identity as ri
from core.resident_identity import (
    CODEX_PCK_V1_FLAG,
    IdentityInputs,
    populate_resident_ctx,
    resolve_resident_identity,
)

_SECRET = b"0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _isolated_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent_dynamic_config.json"))
    monkeypatch.delenv(CODEX_PCK_V1_FLAG, raising=False)


class _Host:
    def owner_token_hash(self, headers: object) -> str:
        del headers
        return "owner-1"


class _Adapter:
    uses_resident_identity = True

    def resident_identity_config(self) -> tuple[bytes, str, bool]:
        return _SECRET, "server-config", True


def _route(request: dict[str, object], headers: dict[str, str], handler_profile: Any = None, with_handler: bool = True) -> Any:
    route = SimpleNamespace(host=_Host(), request=request, headers=headers)
    if with_handler:
        handler = SimpleNamespace(headers=headers)
        if handler_profile is not None:
            handler._review_profile = handler_profile
        route.handler = handler
    return route


def _captured_profile(monkeypatch: pytest.MonkeyPatch, route: Any, extra: dict[str, Any]) -> str:
    seen: list[IdentityInputs] = []
    real = ri.resolve_resident_identity

    def _spy(inputs: IdentityInputs) -> Any:
        seen.append(inputs)
        return real(inputs)

    monkeypatch.setattr(ri, "resolve_resident_identity", _spy)
    populate_resident_ctx(route, {}, extra, adapter=_Adapter())
    return seen[0].review_profile


_REQ = {"chat_id": "chat-1"}


def test_default_is_standard(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _captured_profile(monkeypatch, _route(_REQ, {}), {}) == "standard"


def test_header_is_used_when_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    route = _route(_REQ, {"X-Review-Profile": "zero-canon"})
    assert _captured_profile(monkeypatch, route, {}) == "zero-canon"


def test_handler_beats_header(monkeypatch: pytest.MonkeyPatch) -> None:
    route = _route(_REQ, {"X-Review-Profile": "zero-canon"}, handler_profile="standard")
    assert _captured_profile(monkeypatch, route, {}) == "standard"


def test_extra_beats_handler_and_header(monkeypatch: pytest.MonkeyPatch) -> None:
    route = _route(_REQ, {"X-Review-Profile": "standard"}, handler_profile="standard")
    assert _captured_profile(monkeypatch, route, {"review_profile": "zero-canon"}) == "zero-canon"


def test_extra_standard_beats_header_zero_canon(monkeypatch: pytest.MonkeyPatch) -> None:
    route = _route(_REQ, {"X-Review-Profile": "zero-canon"})
    assert _captured_profile(monkeypatch, route, {"review_profile": "standard"}) == "standard"


def test_header_works_without_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    route = _route(_REQ, {"X-Review-Profile": "zero-canon"}, with_handler=False)
    assert _captured_profile(monkeypatch, route, {}) == "zero-canon"


@pytest.mark.parametrize("spoof", ["bogus", "zero-canon-evil", "zero_canon", "standard;zero-canon", "*", "\x00", "x" * 5000])
def test_unknown_header_degrades_to_standard(monkeypatch: pytest.MonkeyPatch, spoof: str) -> None:
    assert _captured_profile(monkeypatch, _route(_REQ, {"X-Review-Profile": spoof}), {}) == "standard"


def test_unknown_handler_profile_falls_through_to_valid_header(monkeypatch: pytest.MonkeyPatch) -> None:
    route = _route(_REQ, {"X-Review-Profile": "zero-canon"}, handler_profile="bogus")
    assert _captured_profile(monkeypatch, route, {}) == "zero-canon"


@pytest.mark.parametrize("bad", ["bogus", 123, ["zero-canon"], {"a": 1}])
def test_unknown_extra_falls_through_to_valid_lower_precedence(monkeypatch: pytest.MonkeyPatch, bad: Any) -> None:
    route = _route(_REQ, {"X-Review-Profile": "zero-canon"})
    assert _captured_profile(monkeypatch, route, {"review_profile": bad}) == "zero-canon"


def test_unknown_extra_and_handler_fall_through_to_valid_header(monkeypatch: pytest.MonkeyPatch) -> None:
    route = _route(_REQ, {"X-Review-Profile": "zero-canon"}, handler_profile="bogus")
    assert _captured_profile(monkeypatch, route, {"review_profile": "bogus"}) == "zero-canon"


def test_all_unknown_candidates_default_to_standard(monkeypatch: pytest.MonkeyPatch) -> None:
    route = _route(_REQ, {"X-Review-Profile": "bogus"}, handler_profile="bogus")
    assert _captured_profile(monkeypatch, route, {"review_profile": "bogus"}) == "standard"


def test_spoofed_header_does_not_produce_zero_canon_identity() -> None:
    ctx: dict[str, Any] = {}
    populate_resident_ctx(_route(_REQ, {"X-Review-Profile": "ZERO-CANON-evil"}), ctx, {}, adapter=_Adapter())
    identity = ctx["resident_identity"]
    assert not identity.degradation_reason.startswith("zero_canon")
    assert not identity.ephemeral


def test_valid_zero_canon_header_reaches_zero_canon_identity() -> None:
    ctx: dict[str, Any] = {}
    populate_resident_ctx(_route(_REQ, {"X-Review-Profile": "zero-canon"}), ctx, {}, adapter=_Adapter())
    assert ctx["resident_identity"].degradation_reason.startswith("zero_canon")


def test_pck_v1_affinity_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CODEX_PCK_V1_FLAG, "true")
    request = {"prompt_cache_key": "raw-pck-123"}
    ctx: dict[str, Any] = {}
    populate_resident_ctx(_route(request, {}), ctx, {}, adapter=_Adapter())
    got = ctx["resident_identity"]
    expected = resolve_resident_identity(
        IdentityInputs(
            request=request,
            headers={},
            extra={},
            secret=_SECRET,
            trusted_principal_hash="owner-1",
            review_profile="standard",
        )
    )
    assert got.degradation_reason == "pck_v1_affinity"
    assert got.scoped_session_id == expected.scoped_session_id
    assert got.cache_key == expected.cache_key
