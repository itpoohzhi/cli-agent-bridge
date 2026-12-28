"""Ограниченное параллельное завершение потомков хаба при drain/SIGTERM (`AbandonProcessGroup=true`).

Инвариант: `budget (11 с) + страховка (2 с) + sweep (1 с) < BRIDGE_SHUTDOWN_GRACE_S (15 с) < BRIDGE_DRAIN_TAIL_S (20 с)`.
Этапы описаны декларативно (`LifecycleDescriptor`): фазы -> топологические волны, каждая волна параллельно под общим
дедлайном; после него потомки гасятся по реестру групп, затем ограниченный sweep.
"""

from __future__ import annotations
# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false, reportUnusedCallResult=false

import logging
import math
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, cast

from core.adapter_hooks import LifecycleDescriptor, LifecycleOwnership, LifecyclePhase
from core.child_registry import own_registered_pgids
from core.proc_groups import (
    _ChildGroup, child_process_groups, spawn_registered, terminate_proc_groups_parallel,
)
from core.session_plane.zc_env_guard import sweep_orphan_zc_slots
from core.stdio_resident.claude_standby_adapter import shutdown_claude_standby_pool
from core.stdio_resident.claude_thinking_rewriter import shutdown_rewriter
from adapters.stdio_drivers.agy_standby_adapter import shutdown_agy_standby_pool
from core.stdio_resident.codex_standby_adapter import shutdown_codex_standby_pool
from core.stdio_resident.process_reaper import sweep_orphan_sandboxes

BUDGET_ENV = "BRIDGE_HUB_CHILDREN_SHUTDOWN_BUDGET_S"
SAFETY_TERM_ENV, SAFETY_KILL_ENV = "BRIDGE_HUB_SAFETY_TERM_S", "BRIDGE_HUB_SAFETY_KILL_S"
SWEEP_ENV, GRACE_ENV, DEFAULT_SHUTDOWN_GRACE_S = "BRIDGE_HUB_SWEEP_BUDGET_S", "BRIDGE_SHUTDOWN_GRACE_S", 15.0
DEFAULT_SHUTDOWN_BUDGET_S, DEFAULT_SAFETY_TERM_S, DEFAULT_SAFETY_KILL_S = 11.0, 1.0, 1.0
DEFAULT_SWEEP_BUDGET_S = 1.0
DEFAULT_EXTERNAL_IDS: tuple[str, ...] = ("droid",)  # fallback, когда ни один источник не объявил EXTERNAL-дескрипторы
REGISTRY_STEP_NAME = "adapter_registry_shutdown"
_LOGGER = logging.getLogger(__name__)
_REGISTRY_LOCK = threading.Lock()
_REGISTERED: dict[str, LifecycleDescriptor] = {}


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


def register_shutdown_descriptor(desc: LifecycleDescriptor) -> None:
    """Подключает дескриптор остановки (в т.ч. нового адаптера) без правки ядра; одноимённый заменяется."""
    with _REGISTRY_LOCK:
        _REGISTERED[desc.name] = desc


def unregister_shutdown_descriptor(name: str) -> None:
    """Снимает ранее зарегистрированный дескриптор по имени (отсутствующее имя игнорируется)."""
    with _REGISTRY_LOCK:
        _ = _REGISTERED.pop(name, None)


def default_auxiliary_descriptors() -> tuple[LifecycleDescriptor, ...]:
    """Дескрипторы standby-пулов и rewriter; хуки читают атрибуты модуля при вызове (патчатся в тестах)."""
    phase, own = LifecyclePhase.SHUTDOWN, LifecycleOwnership.ADAPTER
    return (
        LifecycleDescriptor("codex_standby_pool", own, phase, 30, hook=lambda: shutdown_codex_standby_pool()),
        LifecycleDescriptor("claude_standby_pool", own, phase, 31, hook=lambda: shutdown_claude_standby_pool()),
        LifecycleDescriptor("claude_thinking_rewriter", own, phase, 32, hook=lambda: shutdown_rewriter()),
        LifecycleDescriptor("agy_standby_pool", own, phase, 33, hook=lambda: shutdown_agy_standby_pool()),
    )


def _adapter_descriptors(backends: Any) -> list[LifecycleDescriptor]:
    """Дескрипторы адаптеров реестра (`lifecycle_descriptors()`); сбой одного адаптера не теряет остальные."""
    getter = getattr(backends, "adapters", None)
    if not callable(getter):
        return []
    found: list[LifecycleDescriptor] = []
    try:
        adapters = list(cast(Sequence[object], getter()))
    except Exception as exc:  # noqa: BLE001 - сбор best-effort: engine-этапы не должны пропасть
        _LOGGER.warning("hub shutdown adapters() failed err=%s", type(exc).__name__)
        return found
    for adapter in adapters:
        provider = getattr(adapter, "lifecycle_descriptors", None)
        try:
            found.extend(cast(Sequence[LifecycleDescriptor], provider()) if callable(provider) else ())
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("hub shutdown lifecycle_descriptors failed err=%s", type(exc).__name__)
    return found


def collect_hub_shutdown_descriptors(
    backends: Any, shutdown_all_fn: Callable[[], object], turn_manager: Any,
    *, extra_descriptors: Sequence[LifecycleDescriptor] = (),
) -> tuple[LifecycleDescriptor, ...]:
    """Собирает все дескрипторы остановки хаба; `exclude` реестра выводится из `EXTERNAL`-дескрипторов (по имени-id)."""
    engine = (
        LifecycleDescriptor("engine_kill_active_turns", LifecycleOwnership.ENGINE, hook=turn_manager.kill_all_active, priority=10),
        LifecycleDescriptor("engine_shutdown_all", LifecycleOwnership.ENGINE, hook=shutdown_all_fn, priority=20),
    )
    with _REGISTRY_LOCK:
        registered = tuple(_REGISTERED.values())
    merged: dict[str, LifecycleDescriptor] = {}
    for desc in (*_adapter_descriptors(backends), *engine, *default_auxiliary_descriptors(), *registered, *extra_descriptors):
        merged[desc.name] = desc
    external = tuple(sorted(n for n, d in merged.items() if d.ownership == LifecycleOwnership.EXTERNAL))
    external_ids = external or DEFAULT_EXTERNAL_IDS
    merged[REGISTRY_STEP_NAME] = LifecycleDescriptor(
        REGISTRY_STEP_NAME, LifecycleOwnership.ENGINE, priority=90, hook=lambda: backends.shutdown(exclude=external_ids)
    )
    return tuple(merged.values())


def _plan_waves(items: Sequence[LifecycleDescriptor]) -> list[list[LifecycleDescriptor]]:
    """Топологические волны одной фазы: зависимости учитываются только на дескрипторы этой же фазы.

    Внутри волны порядок `(priority, name)`; цикл зависимостей не блокирует остановку (остаток идёт одной волной).
    """
    pending = sorted(items, key=lambda d: (d.priority, d.name))
    local, done = {d.name for d in pending}, set[str]()
    waves: list[list[LifecycleDescriptor]] = []
    while pending:
        ready = [d for d in pending if not ((set(d.depends_on) & local) - done)]
        if not ready:
            _LOGGER.warning("hub shutdown dependency cycle among %d steps; running as one wave", len(pending))
            ready = list(pending)
        waves.append(ready)
        done |= {d.name for d in ready}
        ready_ids = {id(d) for d in ready}
        pending = [d for d in pending if id(d) not in ready_ids]
    return waves


def _run_wave(wave: Sequence[LifecycleDescriptor], deadline: float) -> list[str]:
    """Параллельный запуск волны в daemon-потоках; отказ `Thread.start()` пропускает только свой этап."""
    started: list[tuple[str, threading.Thread]] = []
    for desc in wave:
        if desc.hook is None:
            continue
        thread = threading.Thread(target=_best_effort, args=(desc.hook,), daemon=True, name=f"hub-shutdown-{desc.name}")
        try:
            thread.start()
        except RuntimeError:  # не плодим неотслеживаемый сбой до PGID-страховки
            _LOGGER.warning("hub shutdown step thread start failed name=%s; continuing", desc.name)
            continue
        started.append((desc.name, thread))
    for _, thread in started:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    return [name for name, _ in started]


def execute_lifecycle_descriptors(descriptors: Sequence[LifecycleDescriptor], budget_s: float) -> tuple[str, ...]:
    """Выполняет дескрипторы по фазам и волнам под общим `deadline = started + budget_s` (continue-on-error).

    `EXTERNAL` пропускаются (их останавливает владелец). Возвращает имена запущенных этапов в порядке запуска.
    """
    deadline = time.monotonic() + max(0.0, budget_s)
    own = [d for d in descriptors if d.ownership != LifecycleOwnership.EXTERNAL]
    executed: list[str] = []
    for phase in LifecyclePhase:
        for wave in _plan_waves([d for d in own if d.phase == phase]):
            executed.extend(_run_wave(wave, deadline))
    return tuple(executed)


def shutdown_hub_children(
    backends: Any, shutdown_all_fn: Callable[[], object], turn_manager: Any, sweep_fn: Callable[[], object]
) -> None:
    """Гасит всех потомков хаба: дескрипторы по фазам под общим дедлайном, затем страховка по PGID и sweep.

    Весь вызов укладывается в `BRIDGE_SHUTDOWN_GRACE_S` (дедлайн фиксируется на входе).
    """
    budget_s, term_s, kill_s, _ = resolve_shutdown_budgets()
    started = time.monotonic()
    grace_deadline = started + _env_s(GRACE_ENV, DEFAULT_SHUTDOWN_GRACE_S)
    _best_effort(lambda: getattr(spawn_registered, "set_blocked")(True))  # новый spawn после снимка не плодит сирот
    _best_effort(lambda: execute_lifecycle_descriptors(
        collect_hub_shutdown_descriptors(backends, shutdown_all_fn, turn_manager),
        started + budget_s - time.monotonic(),
    ))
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
