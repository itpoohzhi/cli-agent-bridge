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
from dataclasses import dataclass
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
VALID_CORE_STATUSES = frozenset({"OK", "SKIPPED_NO_PYTHON", "FALLBACK_MODE_OFF", "ERROR"})

Report = dict[str, Any]


@dataclass(frozen=True)
class _CoreReport:
    status: str
    raw: Report
    fallback_recommended: bool | None = None
    fallback_reasons: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    affected_tests: tuple[str, ...] = ()
    cache_status: str | None = None
    cache_reason: str | None = None


def _is_target(value: object) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    return bool(stripped) and not stripped.startswith(("-", "@"))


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
        parser.error("--fallback-target must be a nonempty pytest target, not an option or @file")
    return args


def _cache_dir(override: str | None) -> str | None:
    if os.getenv(CACHE_KILL_SWITCH_ENV, "").strip().lower() in TRUE_VALUES:
        return None
    value = override if override is not None else os.getenv(CACHE_DIR_ENV)
    if value is None:
        try:
            home = Path.home()
        except RuntimeError:
            return None
        return str(home / DEFAULT_CACHE_RELATIVE)
    # Do not resolve symlinks: the core must validate the supplied cache path.
    stripped = value.strip()
    return str(Path(stripped).expanduser()) if stripped else None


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


def _invalid_core_report(raw: Report) -> _CoreReport:
    return _CoreReport(status="ERROR", raw=raw, fallback_reasons=("invalid_core_report",))


def _str_tuple(value: object) -> tuple[str, ...] | None:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(cast(list[str], value))
    return None


def _optional_str_tuple(raw: Report, key: str) -> tuple[str, ...] | None:
    return () if key not in raw else _str_tuple(raw[key])


def _optional_str(raw: Report, key: str) -> tuple[bool, str | None]:
    value: object = raw.get(key)
    if value is None or isinstance(value, str):
        return True, value
    return False, None


def _affected_targets(value: object) -> tuple[str, ...] | None:
    items = _str_tuple(value)
    if items is None or not all(_is_target(item) for item in items):
        return None
    return items


def _parse_targets(raw: Report, status: str, recommended: bool | None) -> tuple[str, ...] | None:
    if status == "OK" and recommended is False:
        return _affected_targets(raw.get("affected_tests"))
    return _optional_str_tuple(raw, "affected_tests")


def _parse_cache_fields(raw: Report) -> tuple[str | None, str | None] | None:
    status_ok, cache_status = _optional_str(raw, "cache_status")
    reason_ok, cache_reason = _optional_str(raw, "cache_reason")
    if not status_ok or not reason_ok:
        return None
    return cache_status, cache_reason


def _parse_status_fields(raw: Report, status: str) -> tuple[bool | None, tuple[str, ...]] | None:
    recommended: object = raw.get("fallback_recommended")
    if status in ("OK", "SKIPPED_NO_PYTHON"):
        if not isinstance(recommended, bool):
            return None
        changed = _str_tuple(raw.get("changed_files"))
        return None if changed is None else (recommended, changed)
    if recommended is not None and not isinstance(recommended, bool):
        return None
    changed = _optional_str_tuple(raw, "changed_files")
    return None if changed is None else (recommended, changed)


def _parse_core_report(decoded: object) -> _CoreReport:
    if not isinstance(decoded, dict):
        return _invalid_core_report({})
    raw = cast(Report, decoded)
    status: object = raw.get("status")
    if not isinstance(status, str) or status not in VALID_CORE_STATUSES:
        return _invalid_core_report(raw)
    status_fields = _parse_status_fields(raw, status)
    reasons = _optional_str_tuple(raw, "fallback_reasons")
    cache_fields = _parse_cache_fields(raw)
    if status_fields is None or reasons is None or cache_fields is None:
        return _invalid_core_report(raw)
    recommended, changed = status_fields
    targets = _parse_targets(raw, status, recommended)
    if targets is None:
        return _invalid_core_report(raw)
    cache_status, cache_reason = cache_fields
    return _CoreReport(
        status=status,
        raw=raw,
        fallback_recommended=recommended,
        fallback_reasons=reasons,
        changed_files=changed,
        affected_tests=targets,
        cache_status=cache_status,
        cache_reason=cache_reason,
    )


def _call_core(argv: list[str], mode: str | None) -> tuple[int, _CoreReport, bool]:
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
        return rc, _parse_core_report(decoded), False
    return 2, _invalid_core_report({}), parser_exit


def _selection(core: _CoreReport, rc: int, run: bool) -> tuple[str, bool, list[str]]:
    if core.status == "FALLBACK_MODE_OFF":
        return core.status, True, []
    if rc != 0 or core.status not in ("OK", "SKIPPED_NO_PYTHON") or core.fallback_recommended is None:
        return "ERROR", run, []
    if core.fallback_recommended:
        return core.status, True, []
    if core.status == "SKIPPED_NO_PYTHON":
        return core.status, bool(core.changed_files), []
    return core.status, False, list(core.affected_tests)


def _bridge_report(args: argparse.Namespace, cache_dir: str | None, rc: int, core: _CoreReport) -> Report:
    status, used_fallback, targets = _selection(core, rc, args.run)
    reasons = list(core.fallback_reasons)
    if status == "ERROR" and not reasons:
        reasons = ["core_error"]
    cache_status = core.cache_status
    if cache_status is None and cache_dir is None:
        cache_status = "disabled"
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "selected_targets": [args.fallback_target] if used_fallback else targets,
        "used_fallback": used_fallback,
        "fallback_recommended": used_fallback or status == "ERROR",
        "fallback_reasons": reasons,
        "cache_status": cache_status,
        "cache_reason": core.cache_reason,
        "cache_dir": cache_dir,
        "layer": args.layer,
        "changed_files": list(core.changed_files),
        "affected_tests": list(core.affected_tests),
        "core_report": core.raw,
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
