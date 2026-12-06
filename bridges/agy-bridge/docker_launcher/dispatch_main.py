#!/usr/bin/env python3
"""Thin launcher that delegates to :mod:`agy_docker.dispatch`."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parent))

_MOD = importlib.import_module("agy_docker.dispatch")
_RUN = cast("Callable[[list[str]], int]", getattr(_MOD, "run_dispatch"))

raise SystemExit(_RUN(sys.argv[1:]))
