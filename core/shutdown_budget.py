"""Ограниченная по времени остановка адаптеров и безопасная уборка при выходе."""
from __future__ import annotations

import math
import os
import threading
import time
from typing import Any, Callable

_DEFAULT_BUDGET_S = 20.0


def _budget_from_env() -> float:
    raw = os.environ.get("BRIDGE_BACKEND_SHUTDOWN_BUDGET_S")
    try:
        val = float(raw) if raw else _DEFAULT_BUDGET_S
        return val if math.isfinite(val) and val >= 0.0 else _DEFAULT_BUDGET_S
    except (TypeError, ValueError):
        return _DEFAULT_BUDGET_S


def _close(adapter: Any) -> None:
    try:
        adapter.shutdown()
    except Exception:  # noqa: BLE001 - остановка best-effort
        pass


def bounded_adapters_shutdown(
    adapters, exclude: tuple = (), total_timeout_s: float | None = None
) -> None:
    """Остановить адаптеры параллельно в пределах общего best-effort дедлайна."""
    if total_timeout_s is None:
        total_timeout_s = _budget_from_env()
    deadline = time.monotonic() + max(0.0, float(total_timeout_s))
    threads = []
    for adapter in adapters:
        if adapter.id in exclude:
            continue
        thread = threading.Thread(target=_close, args=(adapter,), daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))


def shutdown_codex_standby() -> None:
    """Best-effort остановка codex_standby_pool через публичный helper адаптера."""
    try:
        from core.stdio_resident.codex_standby_adapter import (
            shutdown_codex_standby_pool,
        )

        shutdown_codex_standby_pool()
    except Exception:  # noqa: BLE001
        pass


def shutdown_backends_and_standby(backends, exclude: tuple = ("droid",)) -> None:
    """Остановить бэкенды, затем (всегда) codex standby pool."""
    try:
        backends.shutdown(exclude=exclude)
    finally:
        shutdown_codex_standby()


def sweep_workspace_safely(
    sweep_fn: Callable[..., Any],
    cutoff_s: float,
    log_fn: Callable[[Exception], Any] | None = None,
) -> None:
    """Уборка workspace, не мешающая остановке: ошибки только логируются."""
    try:
        sweep_fn(cutoff_s=cutoff_s)
    except Exception as exc:  # noqa: BLE001 - уборка не должна мешать остановке
        if log_fn:
            log_fn(exc)
