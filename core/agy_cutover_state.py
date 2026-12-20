"""Планировщик cutover: канонический порядок стадий переключения на single bridge.

Модуль содержит чистую детерминированную логику без I/O и сети:
описание стадий, построение плана и его валидацию.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum


class CutoverStage(str, Enum):
    """Стадии переключения (cutover) в каноническом порядке выполнения."""

    PREPARE = 'PREPARE'
    REPOINT_CLIENTS = 'REPOINT_CLIENTS'
    WARM_RESIDENT = 'WARM_RESIDENT'
    PARITY_GATE = 'PARITY_GATE'
    DRAIN_EXTERNAL = 'DRAIN_EXTERNAL'
    MIGRATE_STATE = 'MIGRATE_STATE'
    VERIFY_STATE = 'VERIFY_STATE'
    SWITCH = 'SWITCH'
    SOAK = 'SOAK'
    RETIRE = 'RETIRE'


CUTOVER_ORDER: tuple[CutoverStage, ...] = (
    CutoverStage.PREPARE,
    CutoverStage.REPOINT_CLIENTS,
    CutoverStage.WARM_RESIDENT,
    CutoverStage.PARITY_GATE,
    CutoverStage.DRAIN_EXTERNAL,
    CutoverStage.MIGRATE_STATE,
    CutoverStage.VERIFY_STATE,
    CutoverStage.SWITCH,
    CutoverStage.SOAK,
    CutoverStage.RETIRE,
)

PARITY_GATE_PASS: str = 'parity_gate_pass'
EXTERNAL_DRAINED: str = 'external_drained'
SOAK_COMPLETE: str = 'soak_complete'

_SEP: str = ', '

_STAGE_PRECONDITIONS: dict[CutoverStage, tuple[str, ...]] = {
    CutoverStage.PREPARE: (),
    CutoverStage.REPOINT_CLIENTS: ('prepare_done',),
    CutoverStage.WARM_RESIDENT: ('hub_slot_pool_ready',),
    CutoverStage.PARITY_GATE: ('hub_resident_warm',),
    CutoverStage.DRAIN_EXTERNAL: ('clients_repointed', PARITY_GATE_PASS),
    CutoverStage.MIGRATE_STATE: (EXTERNAL_DRAINED,),
    CutoverStage.VERIFY_STATE: ('state_migrated',),
    CutoverStage.SWITCH: (
        PARITY_GATE_PASS,
        'state_verified',
        'hub_live_traffic_ok',
    ),
    CutoverStage.SOAK: ('switched',),
    CutoverStage.RETIRE: (SOAK_COMPLETE, EXTERNAL_DRAINED),
}


@dataclass(frozen=True)
class CutoverStep:
    """Шаг плана переключения.

    Attributes:
        stage: стадия переключения.
        preconditions: имена условий, которые должны выполняться до шага.
        requires_parity_gate: нужен ли пройденный parity gate для шага.
    """

    stage: CutoverStage
    preconditions: tuple[str, ...] = ()
    requires_parity_gate: bool = False


def build_cutover_plan() -> list[CutoverStep]:
    """Построить канонический план из 10 шагов в порядке CUTOVER_ORDER.

    Шаг SWITCH требует parity gate, остальные шаги его не требуют.

    Returns:
        Список шагов плана переключения.
    """
    return [
        CutoverStep(
            stage=stage,
            preconditions=_STAGE_PRECONDITIONS[stage],
            requires_parity_gate=stage == CutoverStage.SWITCH,
        )
        for stage in CUTOVER_ORDER
    ]


def _check_order(steps: Sequence[CutoverStep]) -> list[str]:
    """Проверить набор и порядок стадий относительно CUTOVER_ORDER.

    Args:
        steps: проверяемые шаги плана.

    Returns:
        Список ошибок; пустой, если порядок канонический.
    """
    actual = tuple(step.stage for step in steps)
    if actual == CUTOVER_ORDER:
        return []
    errors: list[str] = []
    missing = [s.value for s in CUTOVER_ORDER if s not in actual]
    duplicates = sorted({s.value for s in actual if actual.count(s) > 1})
    if missing:
        errors.append(f'отсутствуют стадии: {_SEP.join(missing)}')
    if duplicates:
        errors.append(f'дублируются стадии: {_SEP.join(duplicates)}')
    if not missing and not duplicates:
        errors.append('нарушен канонический порядок стадий')
    return errors


def _check_switch(steps: Sequence[CutoverStep]) -> list[str]:
    """Проверить, что шаг SWITCH защищён parity gate.

    Args:
        steps: проверяемые шаги плана.

    Returns:
        Список ошибок по шагам SWITCH.
    """
    errors: list[str] = []
    for step in steps:
        if step.stage != CutoverStage.SWITCH:
            continue
        if not step.requires_parity_gate:
            errors.append('SWITCH: requires_parity_gate должен быть True')
        if PARITY_GATE_PASS not in step.preconditions:
            errors.append(f'SWITCH: нет precondition {PARITY_GATE_PASS}')
    return errors


def _check_retire(steps: Sequence[CutoverStep]) -> list[str]:
    """Проверить, что шаг RETIRE требует дренаж внешнего контура и soak.

    Args:
        steps: проверяемые шаги плана.

    Returns:
        Список ошибок по шагам RETIRE.
    """
    errors: list[str] = []
    for step in steps:
        if step.stage != CutoverStage.RETIRE:
            continue
        for required in (EXTERNAL_DRAINED, SOAK_COMPLETE):
            if required not in step.preconditions:
                errors.append(f'RETIRE: нет precondition {required}')
    return errors


def plan_valid(steps: Sequence[CutoverStep]) -> tuple[bool, list[str]]:
    """Проверить корректность плана переключения.

    Контролируются: набор и порядок стадий (без пропусков, дублей и
    перестановок), обязательность parity gate для SWITCH и обязательные
    preconditions каждой стадии.

    Args:
        steps: последовательность шагов плана.

    Returns:
        Кортеж (ok, errors); при ok=True список errors пуст.
    """
    errors: list[str] = []
    errors.extend(_check_order(steps))
    for step in steps:
        for required in _STAGE_PRECONDITIONS.get(step.stage, ()):
            if required not in step.preconditions:
                errors.append(f"{step.stage.value}: нет precondition {required}")
    errors.extend(_check_switch(steps))
    errors.extend(_check_retire(steps))
    return (not errors, errors)
