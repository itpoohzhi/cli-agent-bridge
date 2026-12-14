"""W6: связка retention/recovery и отказ capability до запуска CLI."""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Iterator
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from core import turn_resilience_facade as facade
from core.hot_session_retention_policy import HotSessionIdentity
from core.transport_failure_contracts import RecoveryFlagSnapshot

sys.path.append(str(Path(__file__).resolve().parents[2] / "bridges" / "agy-bridge"))
cap = importlib.import_module("agy_runtime.effort_capability")
IDENTITY = HotSessionIdentity("model-a", "high", "/workspace", "tools", "gateway", "slot-a", "sha:epoch-a")


@pytest.fixture(autouse=True)
def flags(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(facade, "_flags", lambda: RecoveryFlagSnapshot(
        hot_session_retain_on_transient=True, toolcall_error_recovery=True,
    ))
    facade.reset_failure_window()
    yield
    facade.reset_failure_window()


def _invalidate(ctx: dict[str, Any], out: dict[str, Any]) -> bool:
    discarded = Mock()
    facade.invalidate({"sess_key": ("session",), "conversation_id": "-", **ctx}, out, discarded, lambda _: None)
    return not discarded.called


def _failure(**fields: Any) -> dict[str, Any]:
    return {"err": "connection reset by peer", "num_turns": 0, "conversation_id": "-", **fields}


def test_stable_flat_identity_retains() -> None:
    assert _invalidate(asdict(IDENTITY), _failure(**asdict(IDENTITY), mutation_certainty="unmutated"))


@pytest.mark.parametrize("field", tuple(HotSessionIdentity.__dataclass_fields__))
def test_changed_identity_discards(field: str) -> None:
    assert not _invalidate(asdict(IDENTITY), _failure(**asdict(replace(IDENTITY, **{field: "changed"}))))


@pytest.mark.parametrize("certainty", ["uncertain", "mutated", "", None])
@pytest.mark.parametrize("side", ["ctx", "out"])
def test_mutation_must_be_proven_unmutated(certainty: str | None, side: str) -> None:
    ctx, out = asdict(IDENTITY), _failure(**asdict(IDENTITY))
    (ctx if side == "ctx" else out)["mutation_certainty"] = certainty
    assert not _invalidate(ctx, out)


def test_explicit_identity_snapshots() -> None:
    ctx = {"expected_identity": IDENTITY}
    assert _invalidate(ctx, _failure(actual_identity=IDENTITY))
    assert not _invalidate(ctx, _failure(actual_identity=replace(IDENTITY, account_slot="slot-b")))
    assert not _invalidate(ctx, _failure(actual_identity=None))


@pytest.mark.parametrize("field", ["account_slot", "binary_sha_catalog_epoch"])
def test_partial_or_missing_actual_identity_discards(field: str) -> None:
    assert not _invalidate({field: "known"}, _failure())
    assert not _invalidate(asdict(IDENTITY), _failure())
    assert not _invalidate(asdict(IDENTITY), _failure(**{**asdict(IDENTITY), field: None}))


def test_legacy_call_and_ingress_field_aliases() -> None:
    assert _invalidate({}, _failure())
    ctx = {**asdict(IDENTITY), "effort": "high", "tools_fp": "tools"}
    del ctx["effective_effort"], ctx["tools_hash"]
    assert _invalidate(ctx, _failure(**asdict(IDENTITY)))
    ctx["effort_telemetry"] = SimpleNamespace(effective="off")
    assert not _invalidate(ctx, _failure(**asdict(IDENTITY)))


@pytest.mark.parametrize("conflict", [False, True])
def test_recovery_call_id_validation_reaches_facade(conflict: bool) -> None:
    tail, received, logs = SimpleNamespace(), [], []
    facade.observe_record(tail, {"type": "ERROR_MESSAGE", "content": "functionCall error"}, 0)
    calls = [{"id": "call-a", "name": "read", "arguments": {"path": "a"}},
             {"id": "call-a", "name": "read", "arguments": {"path": "b" if conflict else "a"}}]
    text = "".join("<tool_call>" + json.dumps(call) + "</tool_call>" for call in calls)
    facade.observe_record(tail, {"type": "PLANNER_RESPONSE", "status": "DONE", "content": text}, 1)
    ctx = {"tools": [{"function": {"name": "read"}}],
           "recovery_feed": lambda markup: received.append(markup) or True,
           "tool_calls_emitted": lambda: bool(received)}
    out = {"state": "agy_error", "err": "malformed function call", "text": ""}
    facade.recover(ctx, SimpleNamespace(_tail=tail), out, logs.append)
    assert bool(received) is not conflict
    assert out["state"] == ("agy_error" if conflict else "done")
    if conflict:
        assert any("conflicting.call.id" in line for line in logs)
    else:
        assert received[0].count("<tool_call>") == 1


def test_absent_model_never_declares_effort_support() -> None:
    assert cap.declared_support(None) is False
    assert cap.cli_effort(None, "high") == "off"


@pytest.mark.parametrize("effort", [None, "off", "high"])
def test_disappeared_model_is_rejected_before_dispatch(effort: str | None) -> None:
    dispatch = Mock()
    with pytest.raises(cap.EffortRequestError) as exc:
        outcome = cap.validate_pre_dispatch_capability("model-a", effort, None)
        dispatch("model-a", outcome.effective)
    assert exc.value.detail["type"] == "model_not_in_catalog"
    assert exc.value.status_code == 400
    dispatch.assert_not_called()


@pytest.mark.parametrize("supported", [True, False])
def test_known_models_preserve_effort_ratchet(supported: bool) -> None:
    item = {"effort_supported": supported, "efforts": ["off", "high"], "default_effort": "high"}
    outcome = cap.validate_pre_dispatch_capability("model-a", "high", item)
    assert (outcome.logical, outcome.effective) == ("high", "high" if supported else "off")
    assert (outcome.stripped, outcome.degraded) == (not supported, not supported)
    off = cap.validate_pre_dispatch_capability("model-a", "off", item)
    assert off.effective == "off" and not off.stripped and not off.degraded
    assert cap.effort_cli_args(off.effective) == []
    default = cap.validate_pre_dispatch_capability("model-a", None, item)
    assert default.logical == "high" and default.source == "default"


@pytest.mark.parametrize("effort", ["xhigh", 42, "off"])
def test_incompatible_effort_rejects(effort: object) -> None:
    with pytest.raises(cap.EffortRequestError) as exc:
        cap.validate_pre_dispatch_capability("model-a", effort, {"efforts": ["high"], "default_effort": "high"})
    assert exc.value.detail["type"] == "unsupported_reasoning_effort"


@pytest.mark.parametrize("default", [None, "xhigh", "", "  ", 42])
def test_invalid_catalog_default_is_not_dispatched(default: object) -> None:
    with pytest.raises(cap.EffortRequestError):
        cap.validate_pre_dispatch_capability("model-a", None, {"efforts": ["high"], "default_effort": default})


def test_unknown_model_opt_out_still_never_sends_effort() -> None:
    for raw in (None, "off"):
        outcome = cap.validate_pre_dispatch_capability("model-a", raw, None, require_known_model=False)
        assert outcome.effective == "off" and cap.effort_cli_args(outcome.effective) == []
    with pytest.raises(cap.EffortRequestError):
        cap.validate_pre_dispatch_capability("model-a", "high", None, require_known_model=False)


def test_context_uncertainty_cannot_be_overridden_by_result() -> None:
    assert not _invalidate(
        {**asdict(IDENTITY), "mutation_certainty": "uncertain"},
        _failure(**asdict(IDENTITY), mutation_certainty="unmutated"),
    )
