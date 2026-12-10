"""Retained fingerprint decisions and per-turn Muse scope binding."""

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

from __future__ import annotations

import importlib
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from adapters.stdio_drivers import muse_retained_turn as retained
from adapters.stdio_drivers import muse_session_lifecycle as lifecycle
from adapters.stdio_drivers.muse_driver import MuseMspDriver
from adapters.stdio_drivers.muse_retained_turn import MuseTurnInputs, decide_muse_turn
from core.stdio_resident.mcp_capture_server import TurnMcpSessionSpec, TurnWireSessionScope

# Resolve the contract's defining module without coupling tests to a re-export path.
_contract = importlib.import_module(retained.RetainedFingerprint.__module__)
RetainedFingerprint = _contract.RetainedFingerprint
RetainedTurnContract = _contract.RetainedTurnContract
evaluate_retained_decision = _contract.evaluate_retained_decision
mismatch_reason = _contract.mismatch_reason


def fingerprint(**changes: Any) -> Any:
    values: dict[str, Any] = {
        "process_identity": "resident-1",
        "process_generation": 1,
        "scoped_identity": "principal:chat-secret",
        "model_id": "muse-model",
        "effort": "high",
        "cwd": "/workspace",
        "tools_mode": "mcp",
        "tools_digest": "digest-1",
        "gateway_endpoint": "https://gateway.invalid/mcp?token=secret-token",
        "gateway_kind": "persistent",
        "gateway_epoch": 1,
    }
    values.update(changes)
    return RetainedFingerprint(**values)


def contract(fp: Any, **changes: Any) -> Any:
    values: dict[str, Any] = {
        "fingerprint": fp,
        "tracker_action": "delta",
        "allow_retain": True,
        "is_zero_canon": False,
        "mcp_active": True,
        "binding_valid": True,
        "persistent_policy": True,
    }
    values.update(changes)
    return RetainedTurnContract(**values)


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("process_identity", "resident-2"),
        ("process_generation", 0),
        ("scoped_identity", "principal:other-chat"),
        ("model_id", "other-model"),
        ("effort", "low"),
        ("cwd", "/other-workspace"),
        ("tools_mode", "disabled"),
        ("tools_digest", "digest-2"),
        ("gateway_endpoint", "https://other.invalid/mcp"),
        ("gateway_kind", "other-persistent-kind"),
        ("gateway_epoch", 2),
    ],
)
def test_every_discriminator_has_reuse_and_fresh_pairs(field: str, changed: object) -> None:
    old = fingerprint()
    same = replace(old, **{field: getattr(old, field)})
    assert mismatch_reason(old, same) is None
    reused = evaluate_retained_decision(old, "sid-1", contract(same))
    assert reused.kind == "reuse"
    assert not reused.require_full_prompt
    assert not reused.leave_after_turn
    different = replace(old, **{field: changed})
    assert mismatch_reason(old, different) is not None
    fresh = evaluate_retained_decision(old, "sid-1", contract(different))
    assert fresh.kind == "fresh"
    assert fresh.retire_sid == "sid-1"
    assert fresh.require_full_prompt


@pytest.mark.parametrize(
    ("old_generation", "new_generation", "expected"),
    [(0, 1, "reuse"), (1, 1, "reuse"), (2, 1, "fresh")],
)
def test_process_generation_is_monotonic(
    old_generation: int, new_generation: int, expected: str,
) -> None:
    old = fingerprint(process_generation=old_generation)
    new = fingerprint(process_generation=new_generation)
    decision = evaluate_retained_decision(old, "sid-1", contract(new))
    assert decision.kind == expected
    assert (mismatch_reason(old, new) is None) == (expected == "reuse")


def test_gateway_restart_at_same_endpoint_requires_full_prompt() -> None:
    old = fingerprint(gateway_epoch=1)
    new = replace(old, gateway_epoch=2)
    assert new.gateway_endpoint == old.gateway_endpoint
    assert mismatch_reason(old, new) == "gateway_epoch_changed"
    decision = evaluate_retained_decision(old, "sid-1", contract(new))
    assert decision.kind == "fresh"
    assert decision.reason == "gateway_epoch_changed"
    assert decision.require_full_prompt


@pytest.mark.parametrize("existing_sid", [None, "sid-1"])
@pytest.mark.parametrize("ephemeral_kind", [False, True])
def test_ephemeral_mcp_always_leaves_and_replays_full_prompt(
    existing_sid: str | None, ephemeral_kind: bool,
) -> None:
    fp = fingerprint(gateway_kind="ephemeral" if ephemeral_kind else "persistent")
    turn = contract(fp, persistent_policy=ephemeral_kind)
    decision = evaluate_retained_decision(fp, existing_sid, turn)
    assert decision.kind == "fresh"
    assert decision.leave_after_turn
    assert decision.require_full_prompt


@pytest.mark.parametrize("existing_sid", [None, "sid-1"])
def test_zero_canon_always_starts_fresh_and_leaves(existing_sid: str | None) -> None:
    fp = fingerprint()
    decision = evaluate_retained_decision(fp, existing_sid, contract(fp, is_zero_canon=True))
    assert decision.kind == "fresh"
    assert decision.leave_after_turn
    assert decision.require_full_prompt


@pytest.mark.parametrize("gateway_epoch", [0, -1])
@pytest.mark.parametrize("existing_sid", [None, "sid-1"])
def test_active_mcp_invalid_epoch_never_reuses(
    gateway_epoch: int, existing_sid: str | None,
) -> None:
    fp = fingerprint(gateway_epoch=gateway_epoch)
    decision = evaluate_retained_decision(fp, existing_sid, contract(fp))
    assert decision.kind == "fresh"
    assert decision.reason == "invalid_gateway_epoch"
    assert decision.retire_sid == existing_sid
    assert decision.leave_after_turn is True
    assert decision.require_full_prompt is True


def test_active_mcp_rejects_missing_binding() -> None:
    fp = fingerprint()
    decision = evaluate_retained_decision(fp, "sid-1", contract(fp, binding_valid=False))
    assert decision.kind == "reject"
    assert decision.reason == "binding_missing"


def test_fingerprint_repr_redacts_scope_and_gateway_secrets() -> None:
    fp = fingerprint()
    rendered = repr(fp)
    for secret in (fp.scoped_identity, fp.gateway_endpoint, "chat-secret", "secret-token"):
        assert secret not in rendered
    assert "https://" not in rendered


def test_muse_contract_builder_and_decision_agree() -> None:
    inputs = MuseTurnInputs(
        "resident-1", 0, "muse-model", False, False, "full",
        {"conversation_key": "chat-1", "cwd": "/workspace"}, None,
    )
    built = retained.build_muse_turn_contract(inputs)
    assert isinstance(built, RetainedTurnContract)
    fp, first = decide_muse_turn(None, None, inputs)
    assert isinstance(fp, RetainedFingerprint)
    assert first.kind == "fresh"
    newer = replace(inputs, generation=1, tracker_action="delta")
    _, second = decide_muse_turn(fp, "sid-1", newer)
    assert second.kind == "reuse"
    assert not second.require_full_prompt


def test_store_commits_fingerprint_and_reuses_sid() -> None:
    store = lifecycle.MuseSessionLifecycleStore()
    key = lifecycle.SessionKey("resident-1", 0, "muse-model", "/workspace", "", "chat-1")
    inputs = MuseTurnInputs(
        key.handle_id, 0, key.model_id, False, False, "full",
        {"conversation_key": "chat-1", "cwd": key.eff_cwd}, None,
    )
    first = store.plan_turn(key, ephemeral=False, inputs=inputs)
    assert first.start_new
    assert first.fingerprint is not None
    assert store.commit_turn(key, first, ok=True) is None
    warm = store.plan_turn(
        replace(key, generation=1), ephemeral=False,
        inputs=replace(inputs, generation=1, tracker_action="delta"),
    )
    assert warm.sid == first.sid
    assert not warm.start_new
    assert not warm.require_full_prompt


def test_warm_driver_registers_cancel_on_each_scope_without_abort() -> None:
    driver = lifecycle.MuseRetainingDriver()
    handle = SimpleNamespace(slot_id="resident-1", generation=0)
    ctx: dict[str, Any] = {"conversation_key": "chat-1", "cwd": "/workspace"}
    spec = TurnMcpSessionSpec(
        mcp_url="http://127.0.0.1:49999/mcp",
        bearer_token="tok",
        server_name="bridge",
        persistent_gateway=True,
        gateway_kind="persistent",
        gateway_epoch=1,
    )
    scopes = [TurnWireSessionScope(spec), TurnWireSessionScope(spec)]
    key = driver._build_key(handle, ctx)
    first = lifecycle.SessionPlan("sid-1", True, fingerprint=fingerprint())
    warm = replace(first, start_new=False)
    with (
        patch.object(TurnWireSessionScope, "current", side_effect=scopes),
        patch.object(driver.lifecycle, "plan_turn", side_effect=[first, warm]),
        patch.object(MuseMspDriver, "prepare_turn", return_value=True) as start,
        patch.object(driver, "abort_turn") as abort,
    ):
        assert driver.prepare_turn(handle, ctx)
        assert driver.perform_turn_teardown(handle, ctx)
        assert driver.prepare_turn(handle, ctx)
        assert start.call_count == 1
        for scope in scopes:
            payload = scope.build_cancel_payload({"turn_id": "turn-1"})
            assert isinstance(payload, bytes)
            assert b"turn/cancel" in payload
            assert b"sid-1" in payload
        abort.assert_not_called()
    assert driver._in_flight[key.handle_id][1] == warm


@pytest.mark.parametrize("start_new", [False, True])
def test_binding_failure_invalidates_and_clears_in_flight(start_new: bool) -> None:
    driver = lifecycle.MuseRetainingDriver()
    handle = SimpleNamespace(slot_id="resident-1", generation=0)
    ctx: dict[str, Any] = {"conversation_key": "chat-1"}
    key = driver._build_key(handle, ctx)
    plan = lifecycle.SessionPlan("sid-1", start_new, fingerprint=fingerprint())
    _ = driver.lifecycle.commit_turn(key, plan, ok=True)
    with (
        patch.object(TurnWireSessionScope, "current", return_value=None),
        patch.object(driver.lifecycle, "plan_turn", return_value=plan),
        patch.object(MuseMspDriver, "prepare_turn", return_value=True),
        patch.object(lifecycle, "bind_muse_turn_scope", side_effect=RuntimeError("binding failed")),
        pytest.raises(RuntimeError, match="binding failed"),
    ):
        _ = driver.prepare_turn(handle, ctx)
    assert driver.lifecycle.drain() == []
    assert key.handle_id not in driver._in_flight
    assert driver._tls.active is None
