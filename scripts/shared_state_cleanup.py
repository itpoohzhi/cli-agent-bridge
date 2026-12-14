"""Thin FP08/FP09 cleanup CLI using the executable FP05 mutation gate."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.fp08_quarantine_cleanup import run_fp08
from core.fp09_catalog_cleanup import run_fp09
from core.shared_state_gate import MutationAuditReport

__all__ = ["run_fp08", "run_fp09"]


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--port-file", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--ttl-s", type=float, required=True)
    parser.add_argument("--quiet-window-s", type=float, required=True)
    parser.add_argument("--lock-wait-s", type=float, required=True)
    parser.add_argument("--lock-poll-s", type=float, required=True)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="FP05 shared-state cleanup utilities")
    subparsers = parser.add_subparsers(dest="command", required=True)
    fp08 = subparsers.add_parser("fp08-quarantine-v2")
    fp08.add_argument("--quarantine-dir", type=Path, required=True)
    fp08.add_argument("--sentinel-ts", type=float, required=True)
    fp08.add_argument("--now-ts", type=float)
    _add_common(fp08)
    fp09 = subparsers.add_parser("fp09-catalog-lock")
    fp09.add_argument("--catalog-lock", type=Path, required=True)
    fp09.add_argument("--schema-path", type=Path, required=True)
    fp09.add_argument("--adr-ref", required=True)
    fp09.add_argument("--sq-checkpoint-ref", required=True)
    _add_common(fp09)
    return parser


def _run_fp08_args(args: argparse.Namespace) -> MutationAuditReport:
    return run_fp08(
        quarantine_dir=args.quarantine_dir,
        port_file=args.port_file,
        backup_dir=args.backup_dir,
        session_id=args.session_id,
        actor=args.actor,
        ttl_s=args.ttl_s,
        quiet_window_s=args.quiet_window_s,
        lock_wait_s=args.lock_wait_s,
        lock_poll_s=args.lock_poll_s,
        sentinel_ts=args.sentinel_ts,
        now_ts=args.now_ts,
    )


def _run_fp09_args(args: argparse.Namespace) -> MutationAuditReport:
    return run_fp09(
        catalog_lock=args.catalog_lock,
        schema_path=args.schema_path,
        port_file=args.port_file,
        backup_dir=args.backup_dir,
        session_id=args.session_id,
        actor=args.actor,
        ttl_s=args.ttl_s,
        quiet_window_s=args.quiet_window_s,
        lock_wait_s=args.lock_wait_s,
        lock_poll_s=args.lock_poll_s,
        adr_ref=args.adr_ref,
        sq_checkpoint_ref=args.sq_checkpoint_ref,
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        report = (
            _run_fp08_args(args)
            if args.command == "fp08-quarantine-v2"
            else _run_fp09_args(args)
        )
    except Exception as exc:
        print(json.dumps({"error": str(exc), "type": type(exc).__name__}), file=sys.stderr)
        return 1
    print(json.dumps(asdict(report), ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
