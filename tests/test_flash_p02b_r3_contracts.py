"""Regression contracts for p02b-r3 channel classification and tiny windows."""

from unittest.mock import patch

import pytest

from core.output_budget_policy import resolve_output_budget
from core.turn_terminal_facts import TurnTerminalFacts
from core.v2_attempt import BridgeResult, classify_turn_result, classify_turn_terminal_result


@pytest.mark.parametrize(
    "outcome,useful,error,channels,expected",
    [
        ("success", True, False, (True, False, False), BridgeResult.SUCCESS),
        ("success_tool_only", True, False, (False, False, True), BridgeResult.SUCCESS),
        ("no_output_no_answer", False, False, (False, False, False), BridgeResult.EMPTY_RESULT),
        ("reasoning_only_no_answer", False, False, (False, False, False), BridgeResult.EMPTY_RESULT),
        ("reasoning_budget_exhausted", False, False, (False, False, False), BridgeResult.EMPTY_RESULT),
        ("future_useful", True, False, (True, False, False), BridgeResult.SUCCESS),
        ("success", True, True, (True, False, False), BridgeResult.FAILED),
        ("success_tool_only", True, True, (False, False, True), BridgeResult.FAILED),
        ("no_output_no_answer", False, True, (False, False, False), BridgeResult.FAILED),
    ],
)
def test_terminal_channels(outcome, useful, error, channels, expected):
    facts = TurnTerminalFacts(outcome, useful, False, False, None, None, None, 0)
    with patch("core.v2_attempt.classify_turn_result", wraps=classify_turn_result) as classify:
        assert classify_turn_terminal_result(facts, has_error=error) is expected
    classify.assert_called_once_with(
        has_text=channels[0], has_reasoning=channels[1],
        has_tool_calls=channels[2], has_error=error,
    )


@pytest.mark.parametrize("context,margin", [(1, 0), (1000, 125), (8192, 1024), (32768, 1024)])
def test_scaled_default_margin(monkeypatch, context, margin):
    monkeypatch.delenv("BRIDGE_DEFAULT_SAFETY_MARGIN", raising=False)
    result = resolve_output_budget(
        {}, context_window=context, input_upper_bound=0, bound_provenance="exact"
    )
    assert result.error_code is None
    assert result.effective_output_limit == context - margin


@pytest.mark.parametrize("source", ["option", "env"])
@pytest.mark.parametrize("margin", [0, 200, 1024])
def test_explicit_margin(monkeypatch, source, margin):
    monkeypatch.delenv("BRIDGE_DEFAULT_SAFETY_MARGIN", raising=False)
    options = {}
    if source == "option":
        options["safety_margin"] = margin
    else:
        monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", str(margin))
    result = resolve_output_budget(
        {}, context_window=1000, input_upper_bound=0, bound_provenance="exact", **options
    )
    assert result.error_code == ("context_budget_exhausted" if margin >= 1000 else None)
    assert result.effective_output_limit == (None if margin >= 1000 else 1000 - margin)


@pytest.mark.parametrize("raw", ["bad", "-1", ""])
def test_invalid_margin_environment(monkeypatch, raw):
    monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", raw)
    with pytest.raises(ValueError):
        resolve_output_budget({}, context_window=1000)
