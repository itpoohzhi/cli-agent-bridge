"""CLI выбора затронутых Python-тестов."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "dep_graph_core"

from .cache import get_cached_graph
from .io_safe import git_output
from .models import (
    DEFAULT_KILL_SWITCH_ENV_VAR,
    DEFAULT_MODES,
    LAYERS,
    ModeDecision,
    ScanFailure,
    has_python_changes,
    resolve_mode_decision,
    select_incomplete_scan_failures,
)

SCHEMA_VERSION = "dep-graph-core-cli/v1"


class _ParsedArgs(argparse.Namespace):
    repo: Path = Path(".")
    base: str | None = None
    head: str | None = None
    paths: list[str] | None = None
    layer: str = "L2"
    dep_graph_mode: str | None = None
    cache_dir: Path | None = None
    json: bool = False


@dataclass(frozen=True)
class _Options:
    repo: Path
    base: str | None
    head: str | None
    paths: list[str] | None
    layer: str
    dep_graph_mode: str | None
    cache_dir: Path | None
    json: bool


@dataclass(frozen=True)
class _Changes:
    paths: list[str]
    mismatch_reason: str = ""


@dataclass(frozen=True)
class _Report:
    status: str
    mode: ModeDecision
    layer: str
    changed_files: list[str]
    covered_py: list[str] = field(default_factory=list)
    uncovered_files: list[str] = field(default_factory=list)
    affected_tests: list[str] = field(default_factory=list)
    affected_by_layer: dict[str, list[str]] = field(
        default_factory=lambda: {layer: [] for layer in LAYERS}
    )
    incomplete_scan_failures: tuple[ScanFailure, ...] = ()
    unresolved_loaders: list[tuple[str, int, str]] = field(default_factory=list)
    cache_status: str = "disabled"
    cache_reason: str = ""
    cache_key: str = ""
    build_s: float = 0.0
    snapshot_mismatch_reason: str = ""
    fallback_reasons: list[str] = field(default_factory=list)

    @property
    def fallback_recommended(self) -> bool:
        return bool(self.fallback_reasons)


def _parse(argv: Sequence[str]) -> _Options:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, exit_on_error=False)
    _ = parser.add_argument("--repo", type=Path)
    change_source = parser.add_mutually_exclusive_group()
    _ = change_source.add_argument("--base")
    _ = change_source.add_argument("--paths", nargs="+")
    _ = parser.add_argument("--head")
    _ = parser.add_argument("--layer", choices=LAYERS)
    _ = parser.add_argument("--dep-graph-mode", choices=DEFAULT_MODES)
    _ = parser.add_argument("--cache-dir", type=Path)
    _ = parser.add_argument("--json", action="store_true")
    args = _ParsedArgs()
    _, unknown = parser.parse_known_args(argv, namespace=args)
    if unknown:
        raise ValueError(f"unrecognized arguments: {' '.join(unknown)}")
    if args.head is not None and args.base is None:
        raise ValueError("--head requires --base")
    return _Options(
        args.repo, args.base, args.head, args.paths, args.layer,
        args.dep_graph_mode, args.cache_dir, args.json,
    )


def _revision(repo: Path, ref: str) -> str:
    return git_output(repo, ("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")).strip()


def _normalize_path(value: str) -> str:
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"--paths expects a repo-relative file: {value!r}")
    return path.as_posix()


def _diff_paths(repo: Path, *revisions: str) -> set[str]:
    args = ("diff", "--no-relative", "--no-renames", "--name-only", "-z", *revisions, "--")
    return set(filter(None, git_output(repo, args).split("\0")))


def _changes(options: _Options) -> _Changes:
    if options.paths is not None:
        return _Changes(sorted({_normalize_path(path) for path in options.paths}))
    repo = options.repo
    base = _revision(repo, "HEAD" if options.base is None else options.base)
    if options.head is None:
        untracked = git_output(repo, ("ls-files", "--others", "--exclude-standard", "-z"))
        changed = _diff_paths(repo, base).union(filter(None, untracked.split("\0")))
        return _Changes(sorted(changed))

    head = _revision(repo, options.head)
    reason = ""
    if head != _revision(repo, "HEAD"):
        reason = "working tree HEAD differs from --head"
    elif has_python_changes(tuple(_diff_paths(repo, head))):
        reason = "tracked Python files differ from --head"
    return _Changes(sorted(_diff_paths(repo, base, head)), reason)


def _analyze(options: _Options, mode: ModeDecision) -> _Report:
    changes = _changes(options)
    reasons = ["snapshot_mismatch"] if changes.mismatch_reason else []
    changed = changes.paths
    if mode.effective == "off":
        reasons.append("mode_off")
        return _Report(
            "FALLBACK_MODE_OFF", mode, options.layer, changed,
            uncovered_files=changed, snapshot_mismatch_reason=changes.mismatch_reason,
            fallback_reasons=reasons,
        )
    if not has_python_changes(changed):
        if changed:
            reasons.append("uncovered_files")
        return _Report(
            "SKIPPED_NO_PYTHON", mode, options.layer, changed,
            uncovered_files=changed, snapshot_mismatch_reason=changes.mismatch_reason,
            fallback_reasons=reasons,
        )
    return _analyze_python(options, mode, changes, reasons)


def _analyze_python(
    options: _Options, mode: ModeDecision, changes: _Changes, reasons: list[str],
) -> _Report:
    cache = get_cached_graph(options.repo, cache_dir=options.cache_dir)
    graph = cache.graph
    changed = changes.paths
    covered = sorted(graph.index.intersection(changed))
    uncovered = sorted(set(changed) - graph.index)
    incomplete = select_incomplete_scan_failures(graph.scan_failures, {""})
    affected = {layer: sorted(graph.affected_tests(covered, layer)) for layer in LAYERS}
    if uncovered:
        reasons.append("uncovered_files")
    if incomplete:
        reasons.append("incomplete_scan_failures")
    if options.layer == "L2" and graph.unresolved_dyn:
        reasons.append("unresolved_loaders")
    return _Report(
        "OK", mode, options.layer, changed,
        covered_py=covered, uncovered_files=uncovered, affected_tests=affected[options.layer],
        affected_by_layer=affected, incomplete_scan_failures=incomplete,
        unresolved_loaders=graph.unresolved_dyn, cache_status=cache.status,
        cache_reason=cache.reason, cache_key=cache.cache_key, build_s=graph.build_s,
        snapshot_mismatch_reason=changes.mismatch_reason, fallback_reasons=reasons,
    )


def _print_error(exc: Exception, emit_json: bool) -> int:
    message = str(exc)
    if emit_json:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "status": "ERROR", "error": message}))
    else:
        print(f"dep_graph_core: {message}", file=sys.stderr)
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    """Вывести отчёт о затронутых тестах и вернуть код CLI."""
    args = sys.argv[1:] if argv is None else argv
    try:
        options = _parse(args)
        mode = resolve_mode_decision(options.dep_graph_mode)
        if mode.kill_switched:
            print(f"{DEFAULT_KILL_SWITCH_ENV_VAR}: {mode.requested} disabled", file=sys.stderr)
        report = _analyze(options, mode)
    except (ValueError, OSError, subprocess.SubprocessError, argparse.ArgumentError) as exc:
        return _print_error(exc, "--json" in args)
    if options.json:
        print(json.dumps({
            "schema_version": SCHEMA_VERSION, **asdict(report),
            "fallback_recommended": report.fallback_recommended,
            "snapshot_mismatch": bool(report.snapshot_mismatch_reason),
        }, sort_keys=True))
    else:
        print(report.status)
        if report.fallback_recommended:
            print("Fallback recommended")
        for path in report.affected_tests:
            print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
