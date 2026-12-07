from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import cast

REPO_ROOT = Path(__file__).resolve().parents[1]
for import_root in (REPO_ROOT, REPO_ROOT / "bridges" / "agy-bridge"):
    sys.path.insert(0, str(import_root))

if __package__:
    from .runtime_state_probe_support import (
        ProbeConfig,
        run_matrix_probe,
        run_r5_audit,
        run_self_test,
    )
else:
    from runtime_state_probe_support import (
        ProbeConfig,
        run_matrix_probe,
        run_r5_audit,
        run_self_test,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Audit runtime state and resume behavior")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--r5", action="store_true")
    parser.add_argument("--matrix", action="store_true")
    parser.add_argument("--hub-url", default="http://127.0.0.1:8000")
    parser.add_argument("--bridge-url", default="http://127.0.0.1:8001")
    parser.add_argument("--model", default="default")
    parser.add_argument("--slot", default="default")
    parser.add_argument("--expected-slots", type=int, default=1)
    parser.add_argument("--restart-between-turns", action="store_true")
    parser.add_argument("--require-cache-hit", action="store_true")
    parser.add_argument("--report-dir", type=Path, default=Path("reports/runtime-resume"))
    return parser


def _config(values: dict[str, object]) -> ProbeConfig:
    return ProbeConfig(
        hub_url=cast(str, values["hub_url"]),
        bridge_url=cast(str, values["bridge_url"]),
        model=cast(str, values["model"]),
        slot=cast(str, values["slot"]),
        report_dir=cast(Path, values["report_dir"]),
        expected_slots=cast(int, values["expected_slots"]),
        restart_between_turns=values["restart_between_turns"] is True,
        require_cache_hit=values["require_cache_hit"] is True,
    )


def _run_mode(args: dict[str, object]) -> int:
    cfg = _config(args)
    reports: dict[str, object] = {}
    try:
        if args["r5"] is True:
            reports["r5"] = run_r5_audit(cfg)
        if args["matrix"] is True:
            reports["matrix"] = run_matrix_probe(cfg)
        ok = all(
            isinstance(report, dict) and report.get("ok") is True
            for report in reports.values()
        )
    except Exception:
        reports = {"error": "probe_failed"}
        ok = False
    print(json.dumps({"ok": ok, "reports": reports}, sort_keys=True))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    values = cast(dict[str, object], vars(parser.parse_args(argv)))
    if values["self_test"] is True:
        try:
            report = run_self_test()
        except Exception:
            report = {"ok": False, "error": "self_test_failed"}
        print(json.dumps(report, sort_keys=True))
        return 0 if report.get("ok") is True else 1
    if not (values["r5"] or values["matrix"]):
        parser.error("select --self-test, --r5, or --matrix")
    if cast(int, values["expected_slots"]) < 1:
        parser.error("--expected-slots must be positive")
    return _run_mode(values)


if __name__ == "__main__":
    raise SystemExit(main())
