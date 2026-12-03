"""AD-008 structural budget guard: baseline monoliths must not grow, new modules stay small."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MAX_FILE_LOC, MAX_FN_LOC, MAX_ARGS = 300, 40, 6
DRIVER = "adapters/stdio_drivers/muse_driver.py"
CODEC = "adapters/stdio_drivers/muse_codec.py"
START = "adapters/stdio_drivers/muse_session_start.py"
WARM = "core/stdio_resident/muse_warm_client.py"
GUARD = "tests/test_p2_budget_guard.py"
MONOLITHS: dict[str, int] = {DRIVER: 322, "bridges/muse-bridge/server.py": 3670, "bridges/claude-p-bridge/server.py": 1005}
# New pure helper modules introduced by the P2 waves (git-added files are merged in as well).
HELPERS = (START, "core/usage_wire.py", "core/anthropic_cache_control.py", "core/anthropic_cache_tokens.py", WARM)
MUSE_FILES = (DRIVER, CODEC, WARM, START)
NAMED_FUNCTIONS = (
    ("core/usage_wire.py", "build_wire_usage"),
    ("core/anthropic_cache_control.py", "inject_anthropic_cache_control"),
    (DRIVER, "MuseMspDriver.prepare_turn"),
    (DRIVER, "MuseMspDriver.encode_turn"),
)
FORBIDDEN_LITERAL = "muse-wonder-" + "1.0"
_Fn = ast.FunctionDef | ast.AsyncFunctionDef


def _src(rel: str) -> str:
    assert (ROOT / rel).is_file(), f"missing file: {rel}"
    return (ROOT / rel).read_text(encoding="utf-8")


def _loc(rel: str) -> int:
    return len(_src(rel).splitlines())


def _git_new_files() -> list[str]:
    """Untracked and index-added paths; empty when git is unavailable."""
    found: list[str] = []
    for args in (("ls-files", "--others", "--exclude-standard"), ("diff", "--name-only", "--diff-filter=A", "HEAD")):
        try:
            res = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        found.extend(res.stdout.splitlines() if res.returncode == 0 else [])
    return found


def _new_product_files() -> list[str]:
    extra = [p for p in _git_new_files() if p.endswith(".py") and not p.startswith("tests/") and (ROOT / p).is_file()]
    return sorted({*HELPERS, *extra} - set(MONOLITHS))


def _new_test_files() -> list[str]:
    found = {p.relative_to(ROOT).as_posix() for p in ROOT.glob("tests/test_p2_*.py")}
    found.update(p for p in _git_new_files() if p.startswith("tests/") and p.endswith(".py") and (ROOT / p).is_file())
    return sorted(found)


def _arg_count(node: _Fn) -> int:
    a = node.args
    names = [x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs)]
    names += [x.arg for x in (a.vararg, a.kwarg) if x is not None]
    return len([n for n in names if n not in ("self", "cls")])


def _problems(rel: str, fn: _Fn) -> list[str]:
    size, args = (fn.end_lineno or fn.lineno) - fn.lineno + 1, _arg_count(fn)
    return ([f"{rel}:{fn.lineno} {fn.name} has {size} lines"] if size > MAX_FN_LOC else []) + (
        [f"{rel}:{fn.lineno} {fn.name} has {args} args"] if args > MAX_ARGS else []
    )


def _find_function(rel: str, qualname: str) -> _Fn:
    body: list[ast.stmt] = ast.parse(_src(rel)).body
    *scopes, name = qualname.split(".")
    for scope in scopes:
        body = next(n.body for n in body if isinstance(n, ast.ClassDef) and n.name == scope)
    return next(n for n in body if isinstance(n, _Fn) and n.name == name)


@pytest.mark.parametrize(("rel", "limit"), sorted(MONOLITHS.items()))
def test_baseline_monolith_does_not_grow(rel: str, limit: int) -> None:
    assert _loc(rel) <= limit, f"{rel} exceeds baseline budget {limit}"


def test_new_product_files_within_loc_budget() -> None:
    too_big = {p: _loc(p) for p in _new_product_files() if _loc(p) > MAX_FILE_LOC}
    assert not too_big, f"product files over {MAX_FILE_LOC} lines: {too_big}"


def test_new_test_files_within_loc_budget() -> None:
    files = _new_test_files()
    assert GUARD in files and _loc(GUARD) <= 120
    too_big = {p: _loc(p) for p in files if _loc(p) > MAX_FILE_LOC}
    assert not too_big, f"test files over {MAX_FILE_LOC} lines: {too_big}"


def test_helper_functions_within_size_and_arg_budget() -> None:
    fns = [(rel, n) for rel in _new_product_files() for n in ast.walk(ast.parse(_src(rel))) if isinstance(n, _Fn)]
    assert not [p for rel, fn in fns for p in _problems(rel, fn)]


@pytest.mark.parametrize(("rel", "qualname"), NAMED_FUNCTIONS)
def test_named_modified_functions_within_budget(rel: str, qualname: str) -> None:
    assert not _problems(rel, _find_function(rel, qualname))


@pytest.mark.parametrize("rel", MUSE_FILES)
def test_no_muse_wonder_literal(rel: str) -> None:
    assert FORBIDDEN_LITERAL not in _src(rel)
