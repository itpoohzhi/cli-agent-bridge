from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest
import yaml

from core import simple_yaml
from core.model_fallback_chain import FallbackCatalog, load_chains
from core.quota_fallback_dispatch import (
    DispatchPorts,
    DispatchResponse,
    FallbackDispatcher,
)

ROOT = Path(__file__).resolve().parents[1]


def _catalog(tmp_path: Path, overrides: Mapping[str, object]) -> FallbackCatalog:
    chain: dict[str, object] = {
        "declared_context_window": 1000,
        "disabled_target": "model-b",
        "candidates": [
            {"model": model, "cost_class": "subscription", "context_window": 1000}
            for model in ("model-a", "model-b")
        ],
        **overrides,
    }
    _ = (tmp_path / "chain.yaml").write_text(json.dumps({"chains": {"alias": chain}}))
    return load_chains(tmp_path, env={})


class FakeBreaker:
    def is_blocked(self, model_id: str) -> bool:
        _ = model_id
        return False

    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
        raise AssertionError(f"unexpected quota failure: {model_id}, {ttl_s}, {reason}")


class FakeTransport:
    def __init__(self, failover: bool) -> None:
        self.failover: bool = failover
        self.calls: list[dict[str, object]] = []

    async def send(self, request: Mapping[str, object], timeout: float | None) -> DispatchResponse:
        _ = timeout
        self.calls.append(dict(request))
        status = 503 if self.failover and len(self.calls) == 1 else 200
        return DispatchResponse(status_code=status, payload={"model": request["model"]})


@pytest.mark.parametrize("raw", ["off", "low", "high", " LOW ", "High"])
async def test_parse_valid_effort(raw: str) -> None:
    """AC1: canonical effort values normalize without aliases."""
    from core.fallback_chain_overrides import parse_effort_override

    assert parse_effort_override(raw, "chain") == raw.strip().lower()


@pytest.mark.parametrize("raw", [None, "", " \t "])
async def test_parse_absent_effort(raw: object) -> None:
    """AC1: absent and whitespace-only overrides inherit effort."""
    from core.fallback_chain_overrides import parse_effort_override

    assert parse_effort_override(raw, "chain") is None


@pytest.mark.parametrize("raw", [False, 0, 1, [], {}, "unknown", "none"])
async def test_parse_invalid_effort(raw: object) -> None:
    """AC1: invalid types and noncanonical values fail closed."""
    from core.fallback_chain_overrides import parse_effort_override

    with pytest.raises(ValueError, match="test-context.*effort_override"):
        _ = parse_effort_override(raw, "test-context")


@pytest.mark.parametrize("level", ["chain", "candidate"])
@pytest.mark.parametrize("raw", [False, 7, "invalid"])
async def test_config_load_rejects_invalid_override(tmp_path: Path, level: str, raw: object) -> None:
    """AC2: validation happens at catalog load for both levels."""
    overrides: dict[str, object] = {"effort_override": raw}
    if level == "candidate":
        overrides = {
            "candidates": [
                {
                    "model": m,
                    "cost_class": "subscription",
                    "context_window": 1000,
                    "effort_override": raw,
                }
                for m in ("model-a", "model-b")
            ]
        }
    with pytest.raises(ValueError, match="effort_override"):
        _ = _catalog(tmp_path, overrides)


async def test_config_normalizes_and_defaults(tmp_path: Path) -> None:
    """AC2: chain/candidate values are normalized and default to None."""
    chain = _catalog(tmp_path, {}).chains["alias"]
    assert chain.effort_override is None
    assert all(c.effort_override is None for c in chain.candidates)
    chain = _catalog(tmp_path, {"effort_override": " LOW "}).chains["alias"]
    assert chain.effort_override == "low"
    candidates = [
        {
            "model": m,
            "cost_class": "subscription",
            "context_window": 1000,
            "effort_override": " OFF ",
        }
        for m in ("model-a", "model-b")
    ]
    chain = _catalog(tmp_path, {"candidates": candidates}).chains["alias"]
    assert [c.effort_override for c in chain.candidates] == ["off", "off"]


@pytest.mark.parametrize(
    ("chain", "candidate", "expected"),
    [
        (None, None, None),
        ("low", None, "low"),
        (None, "off", "off"),
        ("low", "high", "high"),
    ],
)
async def test_override_precedence(chain: str | None, candidate: str | None, expected: str | None) -> None:
    """AC1: explicit candidate effort wins over chain effort."""
    from core.fallback_chain_overrides import resolve_effective_effort_override

    assert resolve_effective_effort_override(chain, candidate) == expected


@pytest.mark.parametrize("effort", [None, "low", "off"])
async def test_candidate_request_preserves_input(effort: str | None) -> None:
    """AC1: copy the request and remove conflicting reasoning only when overriding."""
    from core.fallback_chain_overrides import build_candidate_request

    original: dict[str, object] = {
        "model": "alias",
        "reasoning_effort": "high",
        "reasoning": {"effort": "high"},
        "messages": [{"role": "user", "content": "hello"}],
    }
    snapshot = deepcopy(original)
    result = build_candidate_request(MappingProxyType(original), "model-a", effort)
    expected = {**snapshot, "model": "model-a"}
    if effort is not None:
        expected["reasoning_effort"] = effort
        _ = expected.pop("reasoning")
    assert result == expected
    assert original == snapshot and result is not original


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("failover", [False, True])
async def test_dispatch_overrides_every_attempt(tmp_path: Path, enabled: bool, failover: bool) -> None:
    """AC3: high becomes low on each attempt, including the disabled target."""
    catalog = _catalog(tmp_path, {"effort_override": "low"})
    transport = FakeTransport(failover and enabled)
    ports = DispatchPorts(
        send=transport.send,
        breaker=FakeBreaker(),
        record_start_failure=lambda _model, _reason: None,
        monotonic=lambda: 0.0,
    )
    dispatcher = FallbackDispatcher(catalog, ports, {"BRIDGE_MODEL_FALLBACK_ENABLED": str(enabled)})
    request: dict[str, object] = {
        "model": "alias",
        "messages": [],
        "reasoning_effort": "high",
        "reasoning": {"effort": "high"},
    }
    snapshot = deepcopy(request)
    response = await dispatcher.dispatch(request)
    models = ["model-b"] if not enabled else (["model-a", "model-b"] if failover else ["model-a"])
    assert transport.calls == [{"model": m, "messages": [], "reasoning_effort": "low"} for m in models]
    assert response.status_code == 200 and response.payload["model"] == "alias"
    assert request == snapshot


@pytest.mark.parametrize("enabled", [False, True])
async def test_dispatch_candidate_override_wins(tmp_path: Path, enabled: bool) -> None:
    """AC3: disabled target and failover both honor candidate priority."""
    catalog = _catalog(tmp_path, {"effort_override": "low"})
    chain = catalog.chains["alias"]
    candidates = (
        chain.candidates[0],
        replace(chain.candidates[1], effort_override="off"),
    )
    catalog = replace(catalog, chains={"alias": replace(chain, candidates=candidates)})
    transport = FakeTransport(enabled)
    ports = DispatchPorts(
        send=transport.send,
        breaker=FakeBreaker(),
        record_start_failure=lambda _model, _reason: None,
        monotonic=lambda: 0.0,
    )
    dispatcher = FallbackDispatcher(catalog, ports, {"BRIDGE_MODEL_FALLBACK_ENABLED": str(enabled)})
    response = await dispatcher.dispatch({"model": "alias", "messages": [], "reasoning_effort": "high"})
    assert response.status_code == 200
    assert [(r["model"], r["reasoning_effort"]) for r in transport.calls] == (
        [("model-a", "low"), ("model-b", "off")] if enabled else [("model-b", "off")]
    )


async def test_direct_unknown_target_uses_chain_override(tmp_path: Path) -> None:
    """AC3: programmatic chains with an external disabled target inherit the chain."""
    catalog = _catalog(tmp_path, {"effort_override": "low"})
    chain = replace(catalog.chains["alias"], disabled_target="external-model")
    transport = FakeTransport(False)
    ports = DispatchPorts(
        send=transport.send,
        breaker=FakeBreaker(),
        record_start_failure=lambda _model, _reason: None,
    )
    dispatcher = FallbackDispatcher(replace(catalog, chains={"alias": chain}), ports, {})
    response = await dispatcher.dispatch({"model": "alias", "reasoning_effort": "high"})
    assert response.status_code == 200
    assert transport.calls == [{"model": "external-model", "reasoning_effort": "low"}]


@pytest.mark.parametrize("known_alias", [False, True])
async def test_no_override_preserves_client_reasoning(tmp_path: Path, known_alias: bool) -> None:
    """AC3: opt-in policy preserves existing requests without overrides."""
    catalog = _catalog(tmp_path, {})
    transport = FakeTransport(False)
    ports = DispatchPorts(
        send=transport.send,
        breaker=FakeBreaker(),
        record_start_failure=lambda _model, _reason: None,
    )
    dispatcher = FallbackDispatcher(catalog, ports, {})
    model = "alias" if known_alias else "native-model"
    request: dict[str, object] = {
        "model": model,
        "reasoning_effort": "high",
        "reasoning": {"effort": "high"},
    }
    response = await dispatcher.dispatch(request)
    assert response.status_code == 200
    assert transport.calls == [{**request, "model": "model-b" if known_alias else model}]


async def test_real_compaction_yaml_and_parser_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC4: real configuration is low under both YAML implementations."""
    import core.model_fallback_chain as module

    directory = ROOT / "fallback_chains.d"
    text = (directory / "compaction.yaml").read_text()
    assert simple_yaml.loads(text) == yaml.safe_load(text)
    catalog = load_chains(directory, env={})
    assert catalog.chains["compaction-resilient"].effort_override == "low"
    monkeypatch.setattr(module, "yaml", None)
    assert load_chains(directory, env={}) == catalog
