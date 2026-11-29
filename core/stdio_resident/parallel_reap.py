"""Ограниченный параллельный прогон завершений: время `O(1)` по числу слотов, а не `N * grace`."""

from __future__ import annotations

import math
import os
import sys
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor, wait

WORKERS_ENV = "BRIDGE_REAP_MAX_WORKERS"
BUDGET_ENV = "BRIDGE_HUB_CHILDREN_SHUTDOWN_BUDGET_S"  # тот же бюджет, что у `hub_shutdown_hooks`
_DEFAULT_WORKERS = 64  # безопасный fallback; реальное значение задаёт env
_DEFAULT_TIMEOUT_S = 11.0  # fallback бюджета; реальное значение задаёт env


def reap_workers_cap() -> int:
    """Потолок параллельных завершений из `BRIDGE_REAP_MAX_WORKERS` (мусор и `< 1` дают fallback)."""
    try:
        value = int(os.environ.get(WORKERS_ENV, ""))
    except ValueError:
        return _DEFAULT_WORKERS
    return value if value >= 1 else _DEFAULT_WORKERS


def _env_timeout_s() -> float:
    """Бюджет прогона из `BRIDGE_HUB_CHILDREN_SHUTDOWN_BUDGET_S` (мусор, `<= 0`, `inf`/`nan` дают fallback)."""
    try:
        value = float(os.environ.get(BUDGET_ENV, ""))
    except ValueError:
        return _DEFAULT_TIMEOUT_S
    return value if math.isfinite(value) and value > 0 else _DEFAULT_TIMEOUT_S


def map_parallel[T, R](
    fn: Callable[[T], R], items: Iterable[T], *, quiet: bool = False, timeout_s: float | None = None
) -> list[R | None]:
    """Применяет `fn` ко всем элементам разом (порядок результатов сохраняется); 0-1 элемент — без потоков.

    `quiet=True`: сбой элемента (`Exception`) не мешает остальным и даёт `None` в его позиции.
    `timeout_s` (по умолчанию `_env_timeout_s()`): общий потолок ожидания; зависший воркер не блокирует выход
    (`shutdown(wait=False)`), его позиция и не начатый последовательный хвост дают `None`.
    """
    def _call(item: T) -> R | None:
        try:
            return fn(item)
        except Exception:  # noqa: BLE001 - best-effort остановка: остальные элементы идут дальше
            if not quiet:
                raise
            return None

    seq = list(items)
    effective = timeout_s if timeout_s is not None and math.isfinite(timeout_s) and timeout_s > 0 else _env_timeout_s()
    deadline = time.monotonic() + effective

    def _tail(rest: list[T]) -> list[R | None]:  # последовательно (atexit убивает ВСЕ слоты), но в пределах дедлайна
        return [_call(item) if time.monotonic() < deadline else None for item in rest]

    if len(seq) < 2 or sys.is_finalizing():  # при остановке интерпретатора пул потоков недоступен
        return _tail(seq)
    futures: list[Future[R | None]] = []
    ex = ThreadPoolExecutor(max_workers=min(len(seq), reap_workers_cap()), thread_name_prefix="stdio-reap")
    try:
        for item in seq:
            try:
                futures.append(ex.submit(_call, item))
            except RuntimeError:  # `cannot schedule new futures after interpreter shutdown` (atexit-страховка)
                break
        _ = wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        done = [f.result() if f.done() else None for f in futures]
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return [*done, *_tail(seq[len(futures):])]
