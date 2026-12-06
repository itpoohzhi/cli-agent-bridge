#!/usr/bin/env python3
"""L2 thin CLI for restart-free management of the Codex `fast` serviceTier live flag."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.stdio_resident.codex_fast_flag_store import (  # noqa: E402
    FAST_FLAG_PATH_ENV,
    LiveFastFlagState,
    read_codex_fast_status,
    read_raw_live_fast_flag,
    resolve_fast_flag_path,
    write_live_fast_flag,
)


def _opt_str(ns: argparse.Namespace, name: str) -> str | None:
    raw: object = getattr(ns, name, None)
    return str(raw) if isinstance(raw, str) and raw else None


def _target_path(flag_path: str | None, state_dir: str | None) -> Path:
    env = dict(os.environ)
    if flag_path is not None:
        env[FAST_FLAG_PATH_ENV] = flag_path
    elif state_dir is not None:
        _ = env.pop(FAST_FLAG_PATH_ENV, None)
        env["BRIDGE_STATE_DIR"] = state_dir
    return resolve_fast_flag_path(env)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage restart-free Codex fast serviceTier flag.")
    _ = parser.add_argument("--flag-path", default=None, help="Explicit path to codex-fast-flag.json.")
    _ = parser.add_argument("--state-dir", default=None, help="Override BRIDGE_STATE_DIR.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for cmd in ("status", "on", "off", "kill", "unkill"):
        sub = subparsers.add_parser(cmd)
        _ = sub.add_argument("--flag-path", default=argparse.SUPPRESS)
        _ = sub.add_argument("--state-dir", default=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    ns = _build_parser().parse_args(argv)
    command = str(getattr(ns, "command", "status"))
    path = _target_path(_opt_str(ns, "flag_path"), _opt_str(ns, "state_dir"))
    env = {**os.environ, FAST_FLAG_PATH_ENV: str(path)}

    if command == "on":
        _ = write_live_fast_flag(path, LiveFastFlagState(fast_all=True, killswitch=False))
    elif command == "off":
        raw = read_raw_live_fast_flag(env)
        _ = write_live_fast_flag(path, LiveFastFlagState(fast_all=False, killswitch=raw.killswitch))
    elif command == "kill":
        _ = write_live_fast_flag(path, LiveFastFlagState(fast_all=False, killswitch=True))
    elif command == "unkill":
        raw = read_raw_live_fast_flag(env)
        _ = write_live_fast_flag(path, LiveFastFlagState(fast_all=raw.fast_all, killswitch=False))

    print(json.dumps(asdict(read_codex_fast_status(env)), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
