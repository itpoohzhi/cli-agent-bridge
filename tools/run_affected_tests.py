"""Select or run affected tests using the vendored dependency graph CLI."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Any, cast

from dep_graph_core import cli as core_cli

CACHE_DIR_ENV = "BRIDGE_DEP_GRAPH_CACHE_DIR"
CACHE_KILL_SWITCH_ENV = "BRIDGE_DEP_GRAPH_CACHE_KILL_SWITCH"
LAYER_ENV = "BRIDGE_DEP_GRAPH_LAYER"
FALLBACK_TARGET_ENV = "BRIDGE_DEP_GRAPH_FALLBACK_TARGET"
MODE_ENV = "DEP_GRAPH_MODE"
DEFAULT_REPO = Path(__file__).resolve().parents[1]
DEFAULT_CACHE_RELATIVE = Path(".cache") / "cli-agent-bridge" / "dep-graph"
DEFAULT_LAYER = "L2"
DEFAULT_FALLBACK_TARGET = "tests"
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
SCHEMA_VERSION = "bridge-dep-graph-selector/v1"

Report = dict[str, Any]


def _is_target(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not value.startswith("-")


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    changes = parser.add_mutually_exclusive_group()
    changes.add_argument("--base")
    changes.add_argument("--paths", nargs="+")
    parser.add_argument("--head")
    parser.add_argument("--layer", choices=("L1", "L2"), default=os.getenv(LAYER_ENV, DEFAULT_LAYER))
    parser.add_argument("--dep-graph-mode", choices=("off", "direct"))
    parser.add_argument("--cache-dir")
    parser.add_argument("--fallback-target", default=os.getenv(FALLBACK_TARGET_ENV, DEFAULT_FALLBACK_TARGET))
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args(argv)
    if args.head is not None and args.base is None:
        parser.error("--head requires --base")
    if args.base == "" or args.head == "":
        parser.error("--base and --head require nonempty refs")
    if args.layer not in ("L1", "L2"):
        parser.error(f"{LAYER_ENV} must be L1 or L2")
    if not _is_target(args.fallback_target):
        parser.error("--fallback-target must be a nonempty pytest target, not an option")
    return args


def _cache_dir(override: str | None) -> str | None:
    if os.getenv(CACHE_KILL_SWITCH_ENV, "").strip().lower() in TRUE_VALUES:
        return None
    value = override if override is not None else os.getenv(CACHE_DIR_ENV)
    if value is None:
        return str(Path.home() / DEFAULT_CACHE_RELATIVE)
    # Do not resolve symlinks: the core must validate the supplied cache path.
    return str(Path(value).expanduser()) if value else None


def _core_args(args: argparse.Namespace, cache_dir: str | None) -> list[str]:
    argv = ["--json", "--repo", str(args.repo), "--layer", args.layer]
    if cache_dir is not None:
        argv.append(f"--cache-dir={cache_dir}")
    if args.base is not None:
        argv.append(f"--base={args.base}")
    if args.head is not None:
        argv.append(f"--head={args.head}")
    if args.paths is not None:
        argv.extend(["--paths", *args.paths])
    return argv


@contextmanager
def _mode_override(mode: str | None) -> Iterator[None]:
    if mode is None:
        yield
        return
    previous = os.environ.get(MODE_ENV)
    os.environ[MODE_ENV] = mode
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(MODE_ENV, None)
        else:
            os.environ[MODE_ENV] = previous


def _call_core(argv: list[str], mode: str | None) -> tuple[int, Report, bool]:
    output = io.StringIO()
    rc = 2
    parser_exit = False
    try:
        # Leave stderr alone so the core's kill-switch warning is visible.
        with _mode_override(mode), redirect_stdout(output):
            rc = core_cli.main(argv)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 2
        parser_exit = rc == 2
    except Exception as exc:
        print(f"dep_graph_core failed: {exc}", file=sys.stderr)
    try:
        decoded: object = json.loads(output.getvalue())
    except ValueError:
        decoded = None
    if isinstance(decoded, dict):
        return rc, cast(Report, decoded), False
    return 2, {}, parser_exit


def _affected_targets(value: object) -> list[str] | None:
    if isinstance(value, list) and all(_is_target(item) for item in value):
        return cast(list[str], value)
    return None


def _selection(core: Report, rc: int, run: bool) -> tuple[str, bool, list[str]]:
    status = str(core.get("status"))
    if status == "FALLBACK_MODE_OFF":
        return status, True, []
    if rc != 0 or status not in ("OK", "SKIPPED_NO_PYTHON"):
        return "ERROR", run, []
    recommended = core.get("fallback_recommended")
    if not isinstance(recommended, bool):
        return "ERROR", run, []
    if recommended:
        return status, True, []
    if status == "SKIPPED_NO_PYTHON":
        return status, bool(core.get("changed_files")), []
    targets = _affected_targets(core.get("affected_tests"))
    if targets is None:
        return "ERROR", run, []
    return status, False, targets


def _bridge_report(args: argparse.Namespace, cache_dir: str | None, rc: int, core: Report) -> Report:
    status, used_fallback, targets = _selection(core, rc, args.run)
    reasons = core.get("fallback_reasons") or []
    if status == "ERROR" and not reasons:
        reasons = ["core_error"]
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "selected_targets": [args.fallback_target] if used_fallback else targets,
        "used_fallback": used_fallback,
        "fallback_recommended": used_fallback or status == "ERROR",
        "fallback_reasons": reasons,
        "cache_status": core.get("cache_status", "disabled" if cache_dir is None else None),
        "cache_reason": core.get("cache_reason"),
        "cache_dir": cache_dir,
        "layer": args.layer,
        "changed_files": core.get("changed_files", []),
        "affected_tests": core.get("affected_tests", []),
        "core_report": core,
        "executed": False,
        "pytest_rc": None,
    }


def _finish(args: argparse.Namespace, report: Report) -> int:
    rc = 2 if report["status"] == "ERROR" else 0
    targets: list[str] = report["selected_targets"]
    if args.run and targets:
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", *targets],
                cwd=args.repo,
                stdout=sys.stderr if args.as_json else None,
                check=False,
            )
        except OSError as exc:
            print(f"could not start pytest: {exc}", file=sys.stderr)
            report["status"] = "ERROR"
            rc = 2
        else:
            rc = result.returncode
            report.update(executed=True, pytest_rc=rc)
    if args.as_json:
        print(json.dumps(report))
    else:
        label = " (fallback)" if report["used_fallback"] else ""
        print(f"{report['status']}{label}: {', '.join(targets) or '(no targets)'}")
    return rc


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
        args.repo = args.repo.expanduser().resolve()
        if not args.repo.is_dir():
            raise ValueError(f"not a repository directory: {args.repo}")
        cache_dir = _cache_dir(args.cache_dir)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"run_affected_tests: {exc}", file=sys.stderr)
        return 2
    rc, core, argument_error = _call_core(_core_args(args, cache_dir), args.dep_graph_mode)
    if argument_error:
        return 2
    return _finish(args, _bridge_report(args, cache_dir, rc, core))


if __name__ == "__main__":
    raise SystemExit(main())
