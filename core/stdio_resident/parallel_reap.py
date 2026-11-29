"""Ограниченный параллельный прогон завершений: время `O(1)` по числу слотов, а не `N * grace`."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor

WORKERS_ENV = "BRIDGE_REAP_MAX_WORKERS"
_DEFAULT_WORKERS = 64  # безопасный fallback; реальное значение задаёт env


def reap_workers_cap() -> int:
    """Потолок параллельных завершений из `BRIDGE_REAP_MAX_WORKERS` (мусор и `< 1` дают fallback)."""
    try:
        value = int(os.environ.get(WORKERS_ENV, ""))
    except ValueError:
        return _DEFAULT_WORKERS
    return value if value >= 1 else _DEFAULT_WORKERS


def map_parallel[T, R](fn: Callable[[T], R], items: Iterable[T], *, quiet: bool = False) -> list[R | None]:
    """Применяет `fn` ко всем элементам разом (порядок результатов сохраняется); 0-1 элемент — без потоков.

    `quiet=True`: сбой элемента (`Exception`) не мешает остальным и даёт `None` в его позиции.
    """
    def _call(item: T) -> R | None:
        try:
            return fn(item)
        except Exception:  # noqa: BLE001 - best-effort остановка: остальные элементы идут дальше
            if not quiet:
                raise
            return None

    seq = list(items)
    if len(seq) < 2 or sys.is_finalizing():  # при остановке интерпретатора пул потоков недоступен
        return [_call(item) for item in seq]
    futures: list[Future[R | None]] = []
    with ThreadPoolExecutor(max_workers=min(len(seq), reap_workers_cap()), thread_name_prefix="stdio-reap") as ex:
        for item in seq:
            try:
                futures.append(ex.submit(_call, item))
            except RuntimeError:  # `cannot schedule new futures after interpreter shutdown` (atexit-страховка)
                break
        done = [f.result() for f in futures]
    return [*done, *(_call(item) for item in seq[len(futures):])]  # хвост — последовательно, atexit убивает ВСЕ слоты
