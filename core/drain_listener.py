"""Opt-in listener closure before admitted turns are drained."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol, cast

from core.zero_canon_fs import read_gigarc_bool, resolve_hub_dynamic_config


class DrainListener(Protocol):
    """The listener-only operation must preserve all accepted connections."""

    def graceful_close_listener(self) -> None: ...


def close_listener_early(
    server: object | None, log: Callable[[str], None], *, config_path: Path | None = None,
) -> None:
    """Use the shared config precedence; failed close must not abandon the drain.

    `config_path=None` keeps the hub contract (`resolve_hub_dynamic_config()`); a sub-bridge
    passes its own `dynamic_config.json` so the kill-switch is read from its own file.
    """
    path = resolve_hub_dynamic_config() if config_path is None else config_path
    if server is None or not read_gigarc_bool(
        "BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED", path, default=False,
    ):
        return
    try:
        cast(DrainListener, server).graceful_close_listener()
    except Exception as exc:  # noqa: BLE001
        log(f"graceful_close_listener_failed err={exc!r}")
