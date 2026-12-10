"""Ограниченное параллельное завершение потомков хаба при drain/SIGTERM (`AbandonProcessGroup=true`).

Инвариант: `budget (11 с) + страховка (2 с) + sweep (1 с) < BRIDGE_SHUTDOWN_GRACE_S (15 с) < BRIDGE_DRAIN_TAIL_S (20 с)`.
Все этапы идут параллельно под общим дедлайном; после него потомки гасятся по реестру групп, затем ограниченный sweep.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any

from core.child_registry import own_registered_pgids
from core.proc_groups import (
    _ChildGroup, child_process_groups, spawn_registered, terminate_proc_groups_parallel,
)
from core.session_plane.zc_env_guard import sweep_orphan_zc_slots
from core.stdio_resident.claude_standby_adapter import shutdown_claude_standby_pool
from core.stdio_resident.claude_thinking_rewriter import shutdown_rewriter
from core.stdio_resident.codex_standby_adapter import shutdown_codex_standby_pool
from core.stdio_resident.process_reaper import sweep_orphan_sandboxes

BUDGET_ENV = "BRIDGE_HUB_CHILDREN_SHUTDOWN_BUDGET_S"
SAFETY_TERM_ENV, SAFETY_KILL_ENV = "BRIDGE_HUB_SAFETY_TERM_S", "BRIDGE_HUB_SAFETY_KILL_S"
SWEEP_ENV, GRACE_ENV, DEFAULT_SHUTDOWN_GRACE_S = "BRIDGE_HUB_SWEEP_BUDGET_S", "BRIDGE_SHUTDOWN_GRACE_S", 15.0
DEFAULT_SHUTDOWN_BUDGET_S, DEFAULT_SAFETY_TERM_S, DEFAULT_SAFETY_KILL_S = 11.0, 1.0, 1.0
DEFAULT_SWEEP_BUDGET_S = 1.0
_LOGGER = logging.getLogger(__name__)


def _env_s(name: str, default: float) -> float:
    """Секунды из окружения; мусор, `nan`/`inf` и значения `<= 0` дают безопасный fallback."""
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def resolve_shutdown_budgets() -> tuple[float, float, float, float]:
    """`(бюджет этапов, SIGTERM-страховка, SIGKILL-страховка, резерв sweep)` в секундах: env или дефолты модуля.

    Инвариант `сумма <= BRIDGE_SHUTDOWN_GRACE_S`: при превышении все четыре значения пропорционально масштабируются.
    """
    parts = (
        _env_s(BUDGET_ENV, DEFAULT_SHUTDOWN_BUDGET_S), _env_s(SAFETY_TERM_ENV, DEFAULT_SAFETY_TERM_S),
        _env_s(SAFETY_KILL_ENV, DEFAULT_SAFETY_KILL_S), _env_s(SWEEP_ENV, DEFAULT_SWEEP_BUDGET_S),
    )
    grace_cap, total = _env_s(GRACE_ENV, DEFAULT_SHUTDOWN_GRACE_S), sum(parts)
    scale = grace_cap / total if total > grace_cap else 1.0
    return parts[0] * scale, parts[1] * scale, parts[2] * scale, parts[3] * scale


def _best_effort(step: Callable[[], object]) -> None:
    try:
        step()
    except Exception as exc:  # noqa: BLE001 - остановка best-effort: сбой этапа не мешает остальным
        _LOGGER.warning("hub shutdown step failed err=%s", type(exc).__name__)


def _safety_net_groups() -> list[Any]:
    """Прямые потомки (`ps`) плюс PGID этого хаба из `children.json` (resident/standby/muse не только в `proc_groups`)."""
    groups = child_process_groups()
    known = {g.pid for g in groups}
    return [*groups, *(_ChildGroup(pgid) for pgid in sorted(own_registered_pgids() - known))]


def _bounded_sweep(sweep_fn: Callable[[], object], timeout_s: float) -> None:
    """`sweep_fn` в daemon-потоке с join `timeout_s`: зависший sweep не выводит остановку за `BRIDGE_SHUTDOWN_GRACE_S`."""
    if timeout_s <= 0 or sys.is_finalizing():
        _LOGGER.warning("hub shutdown sweep skipped: no time budget left or interpreter finalizing")
        return
    thread = threading.Thread(target=_best_effort, args=(sweep_fn,), daemon=True, name="hub-shutdown-sweep")
    try:
        thread.start()
    except RuntimeError:  # поток не создать при завершении интерпретатора
        _LOGGER.warning("hub shutdown sweep skipped: cannot start thread")
        return
    thread.join(timeout=timeout_s)
    if thread.is_alive():
        _LOGGER.warning("hub shutdown sweep exceeded budget %.2fs; abandoned", timeout_s)


def shutdown_hub_children(
    backends: Any, shutdown_all_fn: Callable[[], object], turn_manager: Any, sweep_fn: Callable[[], object]
) -> None:
    """Гасит всех потомков хаба: этапы параллельно под общим дедлайном, затем страховка по PGID и sweep.

    Весь вызов укладывается в `BRIDGE_SHUTDOWN_GRACE_S` (дедлайн фиксируется на входе).
    """
    budget_s, term_s, kill_s, _ = resolve_shutdown_budgets()
    started = time.monotonic()
    grace_deadline = started + _env_s(GRACE_ENV, DEFAULT_SHUTDOWN_GRACE_S)
    _best_effort(lambda: getattr(spawn_registered, "set_blocked")(True))  # новый spawn после снимка не плодит сирот
    steps: tuple[Callable[[], object], ...] = (
        turn_manager.kill_all_active, shutdown_all_fn, shutdown_codex_standby_pool,
        shutdown_claude_standby_pool, shutdown_rewriter, lambda: backends.shutdown(exclude=("droid",)),
    )
    threads = [
        threading.Thread(target=_best_effort, args=(step,), daemon=True, name="hub-shutdown") for step in steps
    ]
    started_threads: list[threading.Thread] = []
    for thread in threads:
        try:
            thread.start()
        except RuntimeError:  # не плодим неотслеживаемый сбой до PGID-страховки
            _LOGGER.warning("hub shutdown step thread start failed; proceeding to PGID cleanup")
            break
        started_threads.append(thread)
    deadline = started + budget_s
    for thread in started_threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    _best_effort(lambda: terminate_proc_groups_parallel(
        _safety_net_groups(), term_grace_s=term_s, kill_wait_s=kill_s
    ))
    _bounded_sweep(sweep_fn, grace_deadline - time.monotonic())


def reap_hub_startup_artifacts() -> int:
    """Стартовая уборка осиротевших `turn-*` и `zc-*` песочниц после краша хаба (best-effort)."""
    swept = 0
    try:
        swept += sweep_orphan_sandboxes(tempfile.gettempdir())
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("hub startup artifact sweep failed err=%s", type(exc).__name__)
    try:
        swept += sweep_orphan_zc_slots()
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("hub startup zc-slots sweep failed err=%s", type(exc).__name__)
    return swept
