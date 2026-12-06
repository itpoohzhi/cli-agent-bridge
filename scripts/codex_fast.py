#!/usr/bin/env python3
"""CLI for restart-free management of the Codex `fast` serviceTier live flag."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.stdio_resident.codex_service_tier import (  # noqa: E402
    FAST_FLAG_PATH_ENV,
    read_live_fast_flag,
    resolve_fast_flag_path,
)


def _target_path(flag_path: str | None, state_dir: str | None) -> Path:
    env = dict(os.environ)
    if flag_path:
        env[FAST_FLAG_PATH_ENV] = flag_path
    elif state_dir:
        env.pop(FAST_FLAG_PATH_ENV, None)
        env["BRIDGE_STATE_DIR"] = state_dir
    return resolve_fast_flag_path(env)


def _atomic_write_json(path: Path, payload: dict[str, bool]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage restart-free Codex fast serviceTier flag.")
    parser.add_argument("--flag-path", default=None, help="Explicit path to codex-fast-flag.json.")
    parser.add_argument("--state-dir", default=None, help="Override BRIDGE_STATE_DIR.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for cmd in ("status", "on", "off", "kill", "unkill"):
        sub = subparsers.add_parser(cmd)
        sub.add_argument("--flag-path", default=argparse.SUPPRESS)
        sub.add_argument("--state-dir", default=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    path = _target_path(args.flag_path, args.state_dir)
    current = read_live_fast_flag({FAST_FLAG_PATH_ENV: str(path)})
    fast_all = bool(current.get("fast_all", False))
    killswitch = bool(current.get("killswitch", False))

    if args.command == "on":
        fast_all, killswitch = True, False
    elif args.command == "off":
        fast_all = False
    elif args.command == "kill":
        fast_all, killswitch = False, True
    elif args.command == "unkill":
        killswitch = False

    if args.command != "status":
        _atomic_write_json(path, {"fast_all": fast_all, "killswitch": killswitch})

    status = {
        "command": args.command,
        "flag_path": str(path),
        "exists": path.exists(),
        "fast_all": fast_all,
        "killswitch": killswitch,
    }
    print(json.dumps(status, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
