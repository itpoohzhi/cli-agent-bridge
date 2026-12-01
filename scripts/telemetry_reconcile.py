#!/usr/bin/env python3
"""On-demand safe snapshot CLI for reconciling usage.jsonl against live bridge_telemetry.duckdb."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.telemetry_reconcile import reconcile_telemetry  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--jsonl", type=Path, default=Path("~/.dsh/telemetry/usage.jsonl").expanduser())
    ap.add_argument("--cli-jsonl", type=Path, default=None)
    ap.add_argument("--db", type=Path, default=Path("~/.dsh/telemetry/bridge_telemetry.duckdb").expanduser())
    ap.add_argument("--include-cli", action="store_true")
    ap.add_argument("--days", type=float, default=0.0)
    ap.add_argument("--max-attempts", type=int, default=3)
    ap.add_argument("--no-cutoff", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    result = reconcile_telemetry(
        args.jsonl,
        args.db,
        cli_jsonl_path=args.cli_jsonl,
        include_cli=args.include_cli,
        days=args.days,
        max_attempts=args.max_attempts,
        cutoff_at_snapshot=not args.no_cutoff,
    )
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(
            f"status={result['status']} deltas={result.get('deltas', {})} "
            f"missing_in_db={result.get('missing_in_db_count', 0)} "
            f"missing_in_jsonl={result.get('missing_in_jsonl_count', 0)}"
        )
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
