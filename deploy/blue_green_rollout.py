#!/usr/bin/env python3
"""Совместимый фасад `deploy.blue_green_rollout`: реэкспорт канонических модулей rollout.

Собственной логики нет: конфигурация и примитивы транзакции — `deploy.rollout_transaction`,
FSM и CLI — `deploy.rollout_driver`, типы и профили — `deploy.rollout_model`, проверки —
`deploy.rollout_checks`. Прежний entrypoint `python3 deploy/blue_green_rollout.py` сохранён.
"""
from __future__ import annotations

import os as os  # seam: monkeypatch.setattr(bg.os, ...)
from pathlib import Path
import sys
import time as time  # seam: monkeypatch.setattr(bg.time, ...)

# `python3 deploy/blue_green_rollout.py` кладёт в sys.path каталог deploy, а не корень репозитория:
# добавляем корень, чтобы всегда грузился единый канонический пакет `deploy.*`.
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from deploy.rollout_checks import pre_drain, preflight  # noqa: E402
from deploy.rollout_driver import Rollout, main, rollout  # noqa: E402
from deploy.rollout_model import (  # noqa: E402
    HUB_PROFILE, PROFILES, Generation, NotReady, RolloutError, ServiceProfile, auth_token,
    generation, validate_finite_float,
)
from deploy.rollout_transaction import (  # noqa: E402
    Config, Identity, Opener, Runner, Snapshot, active_generation, argument_index,
    check_exit_timeout, choose_generation, decide_recovery, open_local, publish, replace,
    run_command, validate_numbers,
)

__all__ = (
    "Config", "Generation", "HUB_PROFILE", "PROFILES", "Identity", "NotReady", "Opener",
    "Rollout", "RolloutError", "Runner", "ServiceProfile", "Snapshot", "active_generation",
    "argument_index", "auth_token", "check_exit_timeout", "choose_generation", "decide_recovery",
    "generation", "main", "open_local", "pre_drain", "preflight", "publish", "replace", "rollout",
    "run_command", "validate_finite_float", "validate_numbers",
)

if __name__ == "__main__":
    raise SystemExit(main())
