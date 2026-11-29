"""Ограниченный параллельный прогон завершений: время `O(1)` по числу слотов, а не `N * grace`."""

from __future__ import annotations

import math
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable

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
    """Применяет `fn` в daemon-потоках под общим `timeout_s` (без `atexit`-зависаний пула).

    `quiet=True`: сбой элемента (`Exception`) не мешает остальным и даёт `None` в его позиции.
    `timeout_s` (по умолчанию `_env_timeout_s()`): общий дедлайн включая 1 элемент; не завершённые в срок дают `None`.
    """
    seq = list(items)
    if not seq:
        return []
    effective = timeout_s if timeout_s is not None and math.isfinite(timeout_s) and timeout_s > 0 else _env_timeout_s()
    deadline = time.monotonic() + effective
    results: list[R | None] = [None] * len(seq)
    errors: list[Exception | None] = [None] * len(seq)
    done = [False] * len(seq)

    def _run_one(i: int) -> None:
        try:
            results[i] = fn(seq[i])
        except Exception as exc:  # noqa: BLE001 - best-effort остановка: остальные элементы идут дальше
            if not quiet:
                errors[i] = exc
        done[i] = True

    def _tail(start_idx: int) -> None:  # финальный распад интерпретатора: новые потоки не создаются
        for i in range(start_idx, len(seq)):
            if time.monotonic() >= deadline:
                break
            _run_one(i)

    if sys.is_finalizing():
        _tail(0)
    else:
        next_idx, lock, threads = 0, threading.Lock(), []

        def _worker() -> None:
            nonlocal next_idx
            while time.monotonic() < deadline:
                with lock:
                    i = next_idx
                    if i >= len(seq):
                        return
                    next_idx = i + 1
                _run_one(i)

        for _ in range(min(len(seq), reap_workers_cap())):
            thread = threading.Thread(target=_worker, daemon=True, name="stdio-reap")
            try:
                thread.start()
            except RuntimeError:  # `can't create new thread at interpreter shutdown` (atexit-страховка)
                break
            threads.append(thread)
        if not threads:
            _tail(0)
        else:
            for thread in threads:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
    first_exc = next((e for e in errors if e is not None), None)
    if first_exc is not None:
        raise first_exc
    return [results[i] if done[i] else None for i in range(len(seq))]
