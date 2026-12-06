#!/usr/bin/env python3
"""Bootstrap sys.path and delegate to agy_docker.launch.run_launcher."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast


def main() -> int:
    """Resolve the launcher package next to this file and run it."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    mod = importlib.import_module("agy_docker.launch")
    fn = cast("Callable[[list[str]], int]", mod.run_launcher)
    return fn(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
