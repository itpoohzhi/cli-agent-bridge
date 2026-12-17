#!/usr/bin/env python3
# pyright: strict
"""Terminal gate script for Phase 1 thin blue/green retire-dupes work.

Modes:
    python3 tools/phase1_gate.py --offline [--proof-root <path>]
        Runs ruff, basedpyright, the fleet catalog self-check, the full
        Phase 1 test suite, and the drain-policy kill-switch test. Never
        touches the live host. Prints a JSON summary and exits 0 iff all
        checks pass, else 1.
    python3 tools/phase1_gate.py --host-apply [--owner-ack <path>]
        ALWAYS fails closed with HOST_AUTHORIZATION_REQUIRED (exit 75)
        unless an explicit, verified owner authorization receipt is given
        via --owner-ack. This gate never performs a live host apply; it
        only proves the fail-closed authorization contract.

Exit codes: 0 PASS; 1 FAIL (offline checks); 75 HOST_AUTHORIZATION_REQUIRED;
3 usage error.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal, TypedDict

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from deploy.phase1_preparation import PreparationError, assert_host_authorization  # noqa: E402

EXIT_PASS: Final[int] = 0
EXIT_FAIL: Final[int] = 1
EXIT_USAGE: Final[int] = 3
EXIT_HOST_AUTHORIZATION_REQUIRED: Final[int] = 75

PRODUCT_MODULES: Final[tuple[str, ...]] = (
    "core/bridge_env_schema.py",
    "core/bridge_config_domain.py",
    "core/bridge_layout.py",
    "core/retirement_contract.py",
    "adapters/bridge_env_io.py",
    "adapters/bridge_runtime_receipt.py",
    "deploy/generation_invariants.py",
    "deploy/bridge_launch_command.py",
    "deploy/bridge_start.py",
    "deploy/rollout_model.py",
    "deploy/rollout_checks.py",
    "deploy/rollout_transaction.py",
    "deploy/rollout_driver.py",
    "deploy/blue_green_rollout.py",
    "deploy/retirement_reachability.py",
    "deploy/phase1_preparation.py",
    "deploy/phase1_rollback.py",
    "tools/fleet_compile.py",
    "tools/phase1_gate.py",
)

# Curated from git history (W01..W35): every test file touched while
# building the Phase 1 thin blue/green retire-dupes contract (unit,
# integration, architecture guard, NFR, retirement, rollout).
PHASE1_TESTS: Final[tuple[str, ...]] = (
    "tests/test_phase1_architecture_guard.py",
    "tests/test_phase1_migration.py",
    "tests/test_phase1_nfr.py",
    "tests/test_phase1_rollback.py",
    "tests/test_generation_pair_contract.py",
    "tests/test_retirement_images.py",
    "tests/test_retirement_reachability.py",
    "tests/test_bridge_process_receipt.py",
    "tests/test_bridge_start_effective_env.py",
    "tests/test_blue_green_rollout.py",
    "tests/test_blue_green_rollout_agy.py",
    "tests/test_rollout_abc_keepalive.py",
    "tests/test_rollout_compatibility.py",
    "tests/test_rollout_effective_limits.py",
    "tests/test_rollout_snapshot_env.py",
    "tests/unit/test_bridge_env_contract.py",
    "tests/unit/test_bridge_env_security.py",
    "tests/integration/test_agy_workspace_resume.py",
    "tests/integration/test_ledger_crash_identity.py",
    "tests/integration/test_real_ledger_pair.py",
    "tests/integration/test_real_workspace_sweep.py",
)

KILL_SWITCH_TEST: Final[str] = "tests/test_drain_contract_http.py"

Status = Literal["PASS", "FAIL"]

class CheckResult(TypedDict):
    name: str
    status: Status
    returncode: int
    tail: str

class Summary(TypedDict):
    status: Status
    host_authorization_required: bool
    checks: list[CheckResult]

def _tail(text: str, *, lines: int = 40) -> str:
    parts = text.splitlines()
    return "\n".join(parts[-lines:])

def _run(name: str, argv: Sequence[str], *, env: dict[str, str] | None = None) -> CheckResult:
    proc = subprocess.run(argv, cwd=str(_REPO_ROOT), env=env, capture_output=True, text=True, check=False)
    combined = f"{proc.stdout}\n{proc.stderr}" if proc.stderr else proc.stdout
    status: Status = "PASS" if proc.returncode == 0 else "FAIL"
    return {"name": name, "status": status, "returncode": proc.returncode, "tail": _tail(combined)}

def _offline_checks() -> list[CheckResult]:
    checks: list[CheckResult] = []
    checks.append(_run("ruff", [sys.executable, "-m", "ruff", "check", *PRODUCT_MODULES, *PHASE1_TESTS]))
    checks.append(_run("basedpyright", [sys.executable, "-m", "basedpyright", *PRODUCT_MODULES]))
    checks.append(_run("fleet_compile_check", [sys.executable, "tools/fleet_compile.py", "--check"]))
    checks.append(_run("pytest_phase1_suite", [sys.executable, "-m", "pytest", "-q", *PHASE1_TESTS]))
    kill_switch_env = dict(os.environ)
    kill_switch_env["BRIDGE_DRAIN_POLICY_ENABLED"] = "0"
    checks.append(
        _run(
            "pytest_drain_kill_switch",
            [sys.executable, "-m", "pytest", KILL_SWITCH_TEST, "-q", "-k", "kill_switch"],
            env=kill_switch_env,
        )
    )
    return checks

def _write_proof(proof_root: Path, summary: Summary) -> None:
    proof_root.mkdir(parents=True, exist_ok=True)
    _ = (proof_root / "phase1_gate_report.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")

def _run_offline(proof_root: Path | None) -> int:
    checks = _offline_checks()
    overall: Status = "PASS" if all(c["status"] == "PASS" for c in checks) else "FAIL"
    summary: Summary = {"status": overall, "host_authorization_required": True, "checks": checks}
    if proof_root is not None:
        _write_proof(proof_root, summary)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return EXIT_PASS if overall == "PASS" else EXIT_FAIL

def _run_host_apply(owner_ack: Path | None, proof_root: Path | None) -> int:
    check: CheckResult
    if owner_ack is None:
        check = {"name": "host_apply_authorization", "status": "FAIL", "returncode": EXIT_HOST_AUTHORIZATION_REQUIRED, "tail": "HOST_AUTHORIZATION_REQUIRED: --host-apply refused without an explicit owner authorization receipt (--owner-ack <path>)"}
    else:
        try:
            assert_host_authorization((), owner_ack_path=owner_ack)
        except PreparationError as exc:
            check = {"name": "host_apply_authorization", "status": "FAIL", "returncode": EXIT_HOST_AUTHORIZATION_REQUIRED, "tail": f"{exc.code}: {exc.message}"}
        else:
            check = {"name": "host_apply_authorization", "status": "PASS", "returncode": EXIT_PASS, "tail": f"owner authorization receipt verified: {owner_ack}; gate script performs no live host apply"}
    summary: Summary = {"status": check["status"], "host_authorization_required": True, "checks": [check]}
    if proof_root is not None:
        _write_proof(proof_root, summary)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return EXIT_PASS if check["status"] == "PASS" else EXIT_HOST_AUTHORIZATION_REQUIRED

class _CliArgs(argparse.Namespace):
    offline: bool = False
    host_apply: bool = False
    proof_root: Path | None = None
    owner_ack: Path | None = None

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="phase1_gate", description="Terminal offline gate for Phase 1 thin blue/green retire-dupes.")
    mode = parser.add_mutually_exclusive_group(required=True)
    _ = mode.add_argument("--offline", action="store_true", help="run ruff/basedpyright/fleet_compile/pytest checks (read-only, no host apply)")
    _ = mode.add_argument("--host-apply", action="store_true", help="fail-closed unless --owner-ack points at a verified authorization receipt")
    _ = parser.add_argument("--proof-root", type=Path, default=None, help="optional directory to write a JSON summary into")
    _ = parser.add_argument("--owner-ack", type=Path, default=None, help="path to an explicit owner authorization receipt JSON (only for --host-apply)")
    return parser

def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv, namespace=_CliArgs())
    if args.offline:
        return _run_offline(args.proof_root)
    return _run_host_apply(args.owner_ack, args.proof_root)

if __name__ == "__main__":
    sys.exit(main())
