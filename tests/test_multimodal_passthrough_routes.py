from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

import server

from core.backend_adapter import build_catalog
from core.fleet_compiler import default_kinds
from core.catalog_routes import (
    RoutingConfig, compile_model_routing, parse_route, provider_route,
    routes_catalog_hash,
)
from core.fleet_model_validation import IMPLEMENTED_METHODS, validate_proof
from core.model_modalities import supports_images
from core.passthrough_facade import _eligible, _selected
from core.route_eligibility import request_snapshot
from core.routing_contract import FleetViolation, RouteSpec
from core.transport_routing import route_order


METHOD = "passthrough-image-url"
MODEL = "vision-route-test"


def proof() -> dict[str, object]:
    return dict(method=METHOD, impl_version=1, formats=["image/png"],
                efforts_proven=["high"], verified_at="2026-12-10", probe_source="unit")


def test_passthrough_proof_and_shared_registry() -> None:
    """AC1/2: passthrough proof needs no vendor binary; registry is shared."""
    from core import backend_adapter

    validate_proof(MODEL, {"proof": proof()}, METHOD, ["high"])
    assert IMPLEMENTED_METHODS[METHOD] == 1
    assert server.IMPLEMENTED_METHODS is IMPLEMENTED_METHODS
    assert backend_adapter.IMPLEMENTED_METHODS is IMPLEMENTED_METHODS


@pytest.mark.parametrize("field,value,reason", [
    ("verified_at", None, "confirmed_proof_malformed"),
    ("verified_at", "", "confirmed_proof_malformed"),
    ("verified_at", "not-a-date", "confirmed_proof_malformed"),
    ("verified_at", "2026-02-30", "confirmed_proof_malformed"),
    ("formats", [], "confirmed_proof_malformed"),
    ("formats", ["text/plain"], "confirmed_proof_malformed"),
    ("formats", [1], "confirmed_proof_malformed"),
    ("impl_version", 2, "confirmed_proof_malformed"),
    ("impl_version", True, "confirmed_proof_malformed"),
    ("method", "workspace-read", "confirmed_proof_malformed"),
    ("efforts_proven", [], "confirmed_efforts_proven_invalid"),
    ("efforts_proven", ["high", "high"], "confirmed_efforts_proven_invalid"),
    ("efforts_proven", ["low"], "confirmed_efforts_proven_invalid"),
    ("efforts_proven", "high", "confirmed_proof_malformed"),
])
def test_invalid_passthrough_proof(field: str, value: object, reason: str) -> None:
    """AC1: malformed proof and unproven efforts fail closed."""
    record = {**proof(), field: value}
    with pytest.raises(FleetViolation, match=reason):
        validate_proof(MODEL, {"proof": record}, METHOD, ["high"])


@pytest.mark.parametrize("field", list(proof()))
def test_missing_proof_fields(field: str) -> None:
    """AC1: every mandatory field is required, optional metadata is allowed."""
    record = proof()
    del record[field]
    if field == "probe_source":
        validate_proof(MODEL, {"proof": record}, METHOD, ["high"])
    else:
        with pytest.raises(FleetViolation, match="confirmed_proof_malformed"):
            validate_proof(MODEL, {"proof": record}, METHOD, ["high"])


def test_missing_proof() -> None:
    with pytest.raises(FleetViolation, match="confirmed_proof_missing"):
        validate_proof(MODEL, {}, METHOD, ["high"])


@pytest.mark.parametrize("field", ["droid_version", "droid_binary_sha256"])
def test_workspace_proof_still_requires_binary_metadata(field: str) -> None:
    """AC1: workspace-read retains its binary proof contract."""
    record = {**proof(), "method": "workspace-read", "droid_version": "1",
              "droid_binary_sha256": "a" * 64}
    validate_proof(MODEL, {"proof": record}, "workspace-read", ["high"])
    del record[field]
    with pytest.raises(FleetViolation, match="confirmed_proof_malformed"):
        validate_proof(MODEL, {"proof": record}, "workspace-read", ["high"])


def provider(name: str, weight: int, inputs: object = None) -> SimpleNamespace:
    fields = {} if inputs is None else {"input": inputs}
    return SimpleNamespace(provider_id=name, enabled=True, priority=1,
                           transport=SimpleNamespace(bridge=True),
                           routing=RoutingConfig(weight), models_overrides={MODEL: fields})


@pytest.mark.parametrize("inputs", [["text", "image"], ("text", "image")])
def test_route_input_roundtrip_and_hash(inputs: Sequence[str]) -> None:
    """AC3: compiler preserves input while hash excludes modalities."""
    p = provider("vision", 100, inputs)
    record = provider_route(p, MODEL)
    assert record["input"] == ["text", "image"]
    assert parse_route(record) == record
    plain = {key: value for key, value in record.items() if key != "input"}
    assert routes_catalog_hash([plain]) == routes_catalog_hash([record])
    compiled = compile_model_routing([p, provider("text", 0)], "vision", MODEL)
    assert {r["backend"]: r["input"] for r in compiled["routes"]} == {
        "vision": ["text", "image"], "text": ["text"]}
    assert compiled["catalog_hash"] == routes_catalog_hash([plain])


@pytest.mark.parametrize("value", [[], (), "image", None, [""], [" image"], [1], ["a\n"]])
def test_invalid_route_input(value: object) -> None:
    with pytest.raises(ValueError, match="routing_input_invalid"):
        parse_route(dict(route_id="r", backend="b", weight=100, priority=1, input=value))


def test_case_insensitive_sibling_default() -> None:
    compiled = compile_model_routing(
        [provider("vision", 0, ["text", "IMAGE"]), provider("text", 100)], "text", MODEL)
    assert next(r for r in compiled["routes"] if r["backend"] == "text")["input"] == ["text"]
    plain = compile_model_routing([provider("text", 100)], "text", MODEL)
    assert "input" not in plain["routes"][0]


class FakeAdapter:
    kind = "test"
    config = {"enabled": True}

    def preflight(self) -> tuple[bool, str]:
        return True, ""

    def is_healthy(self) -> bool:
        return True

    def get_models(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(id=MODEL)]


class FakeResilience:
    def snapshot(self, backends: Sequence[str]) -> dict[str, object]:
        return {"backends": {b: {"state": "CLOSED"} for b in backends}}


@dataclass
class Route:
    host: object
    model: dict[str, object]
    model_id: str = MODEL


def route_fixture(entries: Sequence[tuple[str, int, object]]) -> Route:
    model = {"input": ["text", "image"], "routing": compile_model_routing(
        [provider(*entry) for entry in entries], entries[0][0], MODEL)}
    host = SimpleNamespace(BACKENDS={e[0]: FakeAdapter() for e in entries},
                           PassthroughAdapter=type("UnusedPassthrough", (), {}),
                           RESILIENCE=FakeResilience())
    return Route(host, model)


@pytest.mark.parametrize("image,expected", [
    (False, ["claude-p", "claude-p-bridge-http"]),
    (True, ["claude-p-bridge-http"]),
])
def test_selected_eligibility_reserve_fallback(image: bool, expected: list[str]) -> None:
    """AC4: image requests select reserve after filtering text owner."""
    route = route_fixture([("claude-p", 100, ["text"]),
                           ("claude-p-bridge-http", 0, ["text", "image"])])
    specs = [RouteSpec.from_document(r) for r in route.model["routing"]["routes"]]
    policy = request_snapshot({"model": MODEL, "messages": [{"role": "user", "content":
        [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
        if image else "hello"}]})
    eligible = [s for s in specs if _eligible(route, s, policy)]
    assert list(route_order(MODEL, route.model, "seed", eligible=eligible)) == expected
    text = next(s for s in specs if s.backend == "claude-p")
    selected, _ = _selected(route, text)
    assert selected.model["input"] == ["text"]
    assert not supports_images(selected.model, MODEL)


def test_step_routes_exclude_text_reserve() -> None:
    """AC4: every image-capable route remains eligible; text reserve is excluded."""
    route = route_fixture([("stepfun-plan", 100, ["text", "image"]),
                           ("opencode-go-step", 0, ["text", "image"]),
                           ("qoder-acp", 0, None)])
    policy = request_snapshot({"model": MODEL, "messages": [
        {"role": "user", "content": [{"type": "image_url"}]}]})
    specs = [RouteSpec.from_document(r) for r in route.model["routing"]["routes"]]
    eligible = [s for s in specs if _eligible(route, s, policy)]
    assert list(route_order(MODEL, route.model, "seed", eligible=eligible)) == [
        "stepfun-plan", "opencode-go-step"]


@pytest.mark.parametrize("routing_enabled,route_enabled,backend_enabled,inputs,expected", [
    (True, True, True, ["text", "image"], ["text", "image"]),
    (False, True, True, ["text", "image"], ["text"]),
    (True, False, True, ["text", "image"], ["text"]),
    (True, True, False, ["text", "image"], ["text"]),
    (True, True, True, ["text"], ["text"]),
])
def test_catalog_modalities(
    monkeypatch: pytest.MonkeyPatch, routing_enabled: bool, route_enabled: bool,
    backend_enabled: bool, inputs: list[str], expected: list[str],
) -> None:
    """AC2: GET models advertises enabled multimodal reserves only."""

    model = {"input": ["text"], "routing": {"enabled": routing_enabled, "routes": [
        {"route_id": "r", "backend": "r", "weight": 0, "priority": 15,
         "enabled": route_enabled, "input": inputs}]}}
    monkeypatch.setattr(server, "FLEET", {"backends": {"r": {"enabled": backend_enabled}},
                                             "models": {MODEL: model}})
    assert server._model_modalities(model, MODEL) == expected
    assert server._model_modalities({}, MODEL) == expected
    assert not supports_images(model, MODEL)
    if not routing_enabled:
        del model["routing"]["routes"][0]["enabled"]
        assert server._model_modalities({}, MODEL) == ["text"]


def test_runtime_passthrough_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: passthrough runtime proof ignores local Droid binary and format limits."""

    monkeypatch.setattr(server, "FLEET", {"technical_ref": {"droid_binary_path": "/absent"},
                                             "image_limits": {"types": ["image/jpeg"]}})
    model = {"images": {"proof": proof()}}
    assert server._image_proof_reason(model, "high") == ""
    assert server._image_proof_reason(model, "low") == "effort"
    model["images"]["proof"]["impl_version"] = 2
    assert server._image_proof_reason(model) == "impl_version"
    model["images"]["proof"].update(impl_version=1, formats=[])
    assert server._image_proof_reason(model) == "formats"


@pytest.mark.parametrize("verified", ["2026-12-10", "2026-12-10T12:30:45Z",
                                     "2026-12-10T12:30:45+03:00"])
def test_normalize_confirmed_passthrough_model(verified: str) -> None:
    """AC1: full fleet normalization accepts confirmed API image models."""
    from core.fleet_model_validation import normalize_model

    images = {"status": "confirmed", "method": METHOD,
              "proof": {**proof(), "verified_at": verified}}
    model = {"id": MODEL, "backend": "api", "efforts": ["high"],
             "default_effort": "high", "input": ["text", "image"], "images": images}
    result = normalize_model(model, MODEL, 3, {"api": {"enabled": True}}, False)
    assert result is not None
    assert result["images"]["proof"] == images["proof"]
    assert result["input"] == ["text", "image"]


def test_catalog_route_with_unlisted_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: missing backend metadata does not hide an enabled route."""

    monkeypatch.setattr(server, "FLEET", {"backends": {}})
    model = {"input": ["text"], "routing": {"routes": [
        {"backend": "unlisted", "input": ["text", "image"]}]}}
    assert server._model_modalities(model, MODEL) == ["text", "image"]


@pytest.mark.parametrize("value", ["text,image", ["text", 1], [], [" image"]])
def test_provider_route_rejects_invalid_input(value: object) -> None:
    """F-006/018/027: declared invalid input reaches strict route validation."""
    with pytest.raises(ValueError, match="routing_input_invalid"):
        provider_route(provider("invalid", 100, value), MODEL)


@pytest.mark.parametrize("field,value,reason", [
    ("impl_version", True, "impl_version"),
    ("impl_version", 1.0, "impl_version"),
    ("efforts_proven", "high", "effort"),
])
def test_runtime_proof_rejects_invalid_types(field: str, value: object, reason: str) -> None:
    """F-017: runtime proof rejects bool/float versions and string efforts."""
    model = {"images": {"proof": {**proof(), field: value}}}
    assert server._image_proof_reason(model, "high") == reason
    if field == "efforts_proven":
        assert server._image_proof_reason(model, "hi") == reason
        assert server._image_proof_reason(model) == reason


def test_real_fleet_modalities(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-001: real raw and normalized fleet expose image reserves consistently."""
    raw = json.loads((Path(__file__).resolve().parents[1] / "fleet.json").read_text())
    compiled = build_catalog(raw, default_kinds(), mode="strict", constraints_enabled=False)
    assert "claude-p-bridge-http" not in raw["backends"]
    assert all(r["backend"] != "claude-p-bridge-http" for m in compiled["models"].values()
               for r in m.get("routing", {}).get("routes", ()))
    expected = {
        "claude-sonnet-5-5": ["text", "image"], "claude-opus-5-5": ["text", "image"],
        "claude-haiku-5-5": ["text", "image"], "step-5": ["text", "image"],
        "glm-5.3-flash": ["text"], "step-3.5-flash": ["text"], "minimax-m4": ["text", "image"],
    }
    for fleet in (compiled, raw):
        monkeypatch.setattr(server, "FLEET", fleet)
        for model_id, modalities in expected.items():
            assert server._model_modalities({}, model_id) == modalities, model_id
    for mid, expected in (
        ("claude-sonnet-5-5", ("claude-p", "confirmed")),
        ("claude-opus-5-5", ("claude-p", "confirmed")),
        ("claude-haiku-5-5", ("opencode-go-claude", "confirmed")),
    ):
        m = compiled["models"][mid]
        assert (m["backend"], m["images"]["status"]) == expected
    for model_id, route_inputs in {
        "claude-sonnet-5-5": {"claude-p": ["text", "image"]},
        "claude-opus-5-5": {"claude-p": ["text", "image"]},
        "claude-haiku-5-5": {"claude-p": ["text"], "opencode-go-claude": ["text", "image"]},
        "step-5": {"stepfun-plan": ["text", "image"], "opencode-go-step": ["text", "image"]},
    }.items():
        routes = {r["backend"]: r for r in compiled["models"][model_id]["routing"]["routes"]}
        for backend, inputs in route_inputs.items():
            assert routes[backend]["input"] == inputs
            assert supports_images(routes[backend]) is ("image" in inputs)
