"""AD-001: route budgets, safe defaults, dialect parity and immutable inputs."""

from __future__ import annotations

# pyright: strict

from copy import deepcopy
from typing import Unpack, cast

import pytest

from core.output_budget_policy import OutputBudgetOptions, resolve_output_budget


@pytest.fixture(autouse=True)
def budget_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "BRIDGE_DEFAULT_SAFETY_MARGIN",
        "BRIDGE_COMPACTION_OUTPUT_DEFAULT",
        "BRIDGE_UNKNOWN_BOUND_OUTPUT_CAP",
        "BRIDGE_DEFAULT_OUTPUT_CAP",
    ):
        monkeypatch.delenv(key, raising=False)


def known_budget(**overrides: Unpack[OutputBudgetOptions]) -> OutputBudgetOptions:
    options: OutputBudgetOptions = {
        "context_window": 1_000_000,
        "route_output_cap": 384_000,
        "input_upper_bound": 9_914,
        "bound_provenance": "exact",
    }
    options.update(overrides)
    return options


@pytest.mark.parametrize("value", [None])
@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
def test_budget_ignored_aliases(value: object, field: str) -> None:
    result = resolve_output_budget({field: value}, **known_budget())
    assert result.error_code is None
    assert result.payload == {"max_tokens": 384_000}


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "1024", [], {}])
@pytest.mark.parametrize("nested", [False, True])
def test_budget_invalid_limits(value: object, nested: bool) -> None:
    payload: dict[str, object] = {"max_completion_tokens": value, "max_tokens": 32}
    if nested:
        payload = {"extra_body": payload}
    result = resolve_output_budget(payload, **known_budget())
    assert result.error_code == "invalid_output_limit"
    assert result.effective_output_limit is None and result.error_message
    assert result.payload == payload


@pytest.mark.parametrize("nested", [False, True])
def test_budget_explicit_minimum_and_extra_body(nested: bool) -> None:
    payload: dict[str, object] = {"max_tokens": 1024, "max_completion_tokens": 2048}
    if nested:
        payload = {"extra_body": {**payload, "keep": "value"}, "max_tokens": 8192}
    before = deepcopy(payload)
    result = resolve_output_budget(payload, **known_budget())
    assert result.effective_output_limit == 1024
    assert result.payload["max_tokens"] == 1024
    assert "max_completion_tokens" not in result.payload
    if nested:
        assert result.payload["extra_body"] == {"keep": "value"}
    assert payload == before


@pytest.mark.parametrize("bound, expected", [(0, 384_000), (700_000, 234_464)])
def test_budget_headroom(bound: int, expected: int) -> None:
    result = resolve_output_budget({}, **known_budget(input_upper_bound=bound, safety_margin=65_536))
    assert result.effective_output_limit == expected
    assert result.error_code is None


@pytest.mark.parametrize("bound", [934_464, 950_000])
@pytest.mark.parametrize("disabled", [False, True])
def test_budget_exhausted(bound: int, disabled: bool) -> None:
    result = resolve_output_budget(
        {}, **known_budget(input_upper_bound=bound, disable_injection=disabled, safety_margin=65_536)
    )
    assert result.error_code == "context_budget_exhausted"
    assert result.effective_output_limit is None and result.error_message


def test_budget_available_boundary_and_explicit_clamping() -> None:
    boundary = resolve_output_budget({}, **known_budget(input_upper_bound=934_463, safety_margin=65_536))
    assert boundary.effective_output_limit == 1
    clamped = resolve_output_budget({"max_tokens": 500_000}, **known_budget())
    assert clamped.effective_output_limit == 384_000
    pressure = resolve_output_budget(
        {"max_tokens": 300_000}, **known_budget(input_upper_bound=700_000, safety_margin=65_536)
    )
    assert pressure.effective_output_limit == 234_464


@pytest.mark.parametrize("route, expected", [(384_000, 65_536), (1000, 1000)])
def test_budget_compaction_cap(route: int, expected: int) -> None:
    result = resolve_output_budget(
        {}, **known_budget(route_output_cap=route, is_compaction=True)
    )
    assert result.effective_output_limit == expected


@pytest.mark.parametrize("provenance", ["unknown", "none", "", "heuristic"])
@pytest.mark.parametrize("bound", [None, 0, 9_914])
def test_budget_untrusted_bound_safety(provenance: str, bound: int | None) -> None:
    result = resolve_output_budget(
        {}, **known_budget(bound_provenance=provenance, input_upper_bound=bound)
    )
    assert result.effective_output_limit == 65_536
    lower = resolve_output_budget(
        {"max_tokens": 123},
        **known_budget(bound_provenance=provenance, input_upper_bound=bound),
    )
    assert lower.effective_output_limit == 123


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
@pytest.mark.parametrize("compact", [False, True])
def test_budget_dialect_idempotence_and_nonmutation(field: str, compact: bool) -> None:
    payload: dict[str, object] = {
        "max_tokens": None,
        "max_completion_tokens": None,
        "extra_body": {"max_tokens": 900_000, "other": 1},
        "messages": [{"role": "user", "content": "synthetic"}],
    }
    before = deepcopy(payload)
    options = known_budget(output_field=field, is_compaction=compact)
    first = resolve_output_budget(payload, **options)
    assert first == resolve_output_budget(first.payload, **options)
    assert first.payload[field] == (65_536 if compact else 384_000)
    assert len({"max_tokens", "max_completion_tokens"} & first.payload.keys()) == 1
    assert payload == before and first.payload is not payload


@pytest.mark.parametrize(
    "metadata_key", ["disable_injection", "disable_output_budget_injection"]
)
def test_budget_legacy_optout(metadata_key: str) -> None:
    payload: dict[str, object] = {"metadata": {metadata_key: True}, "max_tokens": None}
    result = resolve_output_budget(payload)
    assert result.effective_output_limit is None
    assert "max_tokens" not in result.payload
    disabled = resolve_output_budget({}, disable_injection=True)
    assert disabled.payload == {} and disabled.error_code is None
    explicit = resolve_output_budget({"max_tokens": 1024}, disable_injection=True)
    assert explicit.effective_output_limit == 1024


@pytest.mark.parametrize("raw", ["bad", "0", "-3", "True"])
def test_budget_invalid_environment_raises(
    raw: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_UNKNOWN_BOUND_OUTPUT_CAP", raw)
    with pytest.raises(ValueError):
        resolve_output_budget({})


def test_budget_environment_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DEFAULT_OUTPUT_CAP", "300000")
    monkeypatch.setenv("BRIDGE_COMPACTION_OUTPUT_DEFAULT", "2000")
    monkeypatch.setenv("BRIDGE_UNKNOWN_BOUND_OUTPUT_CAP", "4000")
    assert resolve_output_budget({}).effective_output_limit == 4000
    compact = resolve_output_budget({}, **known_budget(is_compaction=True))
    assert compact.effective_output_limit == 2000
    default = resolve_output_budget({}, **known_budget(route_output_cap=None))
    assert default.effective_output_limit == 300000


def test_budget_config_overrides_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", "100")
    options = known_budget(context_window=10_000, input_upper_bound=8000)
    assert resolve_output_budget({}, **options).effective_output_limit == 1900
    override = resolve_output_budget(
        {},
        **known_budget(context_window=10_000, input_upper_bound=8000, safety_margin=0),
    )
    assert override.effective_output_limit == 2000
    safe = resolve_output_budget({}, unknown_bound_output_cap=7)
    assert safe.effective_output_limit == 7
    compact = resolve_output_budget(
        {}, **known_budget(is_compaction=True, compaction_output_default=9)
    )
    assert compact.effective_output_limit == 9


def test_budget_unknown_idempotence_and_false_optout() -> None:
    payload: dict[str, object] = {"metadata": {"disable_injection": False}}
    first = resolve_output_budget(payload)
    assert first.effective_output_limit == 65_536
    assert first == resolve_output_budget(first.payload)


@pytest.mark.parametrize(
    "options",
    [
        {"input_upper_bound": -1},
        {"input_upper_bound": True},
        {"context_window": 0},
        {"route_output_cap": 0},
        {"safety_margin": -1},
        {"unknown_bound_output_cap": 0},
        {"output_field": "other"},
    ],
)
def test_budget_invalid_options(options: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="output budget option"):
        # Runtime callers can supply untyped configuration.
        _ = resolve_output_budget(
            {}, **cast(OutputBudgetOptions, cast(object, options))
        )


def test_default_safety_margin() -> None:
    result = resolve_output_budget({}, **known_budget(input_upper_bound=700_000))
    assert result.effective_output_limit == 298_976
