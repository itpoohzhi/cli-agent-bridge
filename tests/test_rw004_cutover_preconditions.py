"""Проверки обязательных барьеров канонического cutover-плана."""

from dataclasses import replace

import pytest

from core.agy_cutover_state import (
    CutoverStage,
    CutoverStep,
    build_cutover_plan,
    plan_valid,
)


@pytest.mark.parametrize(
    ("stage", "condition"),
    (
        (CutoverStage.REPOINT_CLIENTS, "prepare_done"),
        (CutoverStage.WARM_RESIDENT, "hub_slot_pool_ready"),
        (CutoverStage.PARITY_GATE, "hub_resident_warm"),
        (CutoverStage.DRAIN_EXTERNAL, "clients_repointed"),
        (CutoverStage.DRAIN_EXTERNAL, "parity_gate_pass"),
        (CutoverStage.MIGRATE_STATE, "external_drained"),
        (CutoverStage.VERIFY_STATE, "state_migrated"),
        (CutoverStage.SWITCH, "parity_gate_pass"),
        (CutoverStage.SWITCH, "state_verified"),
        (CutoverStage.SWITCH, "hub_live_traffic_ok"),
        (CutoverStage.SOAK, "switched"),
        (CutoverStage.RETIRE, "soak_complete"),
        (CutoverStage.RETIRE, "external_drained"),
    ),
)
def test_missing_stage_precondition_blocks_plan(stage, condition):
    plan = build_cutover_plan()
    index = next(i for i, step in enumerate(plan) if step.stage == stage)
    step = plan[index]
    assert condition in step.preconditions
    plan[index] = replace(
        step,
        preconditions=tuple(
            item for item in step.preconditions if item != condition
        ),
    )

    ok, errors = plan_valid(plan)

    assert ok is False
    assert any(
        error.startswith(f"{stage.value}:") and condition in error
        for error in errors
    )


def test_drain_without_preconditions_blocks_plan():
    plan = build_cutover_plan()
    plan[4] = CutoverStep(CutoverStage.DRAIN_EXTERNAL)

    ok, errors = plan_valid(plan)

    assert ok is False
    for condition in ("clients_repointed", "parity_gate_pass"):
        assert any(
            error.startswith("DRAIN_EXTERNAL:") and condition in error
            for error in errors
        )


def test_switch_still_requires_parity_gate():
    plan = build_cutover_plan()
    index = next(
        i for i, step in enumerate(plan)
        if step.stage == CutoverStage.SWITCH
    )
    plan[index] = replace(plan[index], requires_parity_gate=False)

    ok, errors = plan_valid(plan)

    assert ok is False
    assert any(
        error.startswith("SWITCH:") and "requires_parity_gate" in error
        for error in errors
    )


def test_canonical_cutover_plan_is_valid():
    assert plan_valid(build_cutover_plan()) == (True, [])
