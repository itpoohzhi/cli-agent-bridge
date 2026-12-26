"""W15 / VER-005: dependency and size ratchets for the echo and tool-call fixes."""

from __future__ import annotations

import ast
import json
import re
import subprocess
from collections.abc import Iterator
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path
from typing import TypedDict, cast

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_BASE_REVISION = "4bd97c864ac25b4426ed2496281f206bc88d6c04"
_BASELINE = _ROOT / ".ai-team/runs/agy-echo-mismatch-and-502-panel/architecture/baseline-monoliths.json"
_CHECKED_MODULES = (
    "core/tool_post_call_policy.py",
    "core/agy_tool_guard_flags.py",
    "core/agy_echo_projection.py",
    "core/agy_resume_plan.py",
    "core/tool_schema_subset.py",
    "core/tool_call_envelope.py",
    "core/tool_fragment_redaction.py",
    "core/tool_block_telemetry.py",
    "core/tool_block_parsing.py",
    "core/agy_flag_config.py",
)
_OPTIONAL_TAIL = "core/tool_post_call_tail.py"
_PURE_MODULES = (
    "core/agy_echo_projection.py",
    "core/tool_schema_subset.py",
    "core/tool_call_envelope.py",
    "core/tool_fragment_redaction.py",
)
_TOOL_EMULATION = "core/tool_emulation.py"
_MONOLITHS = (
    _TOOL_EMULATION,
    "adapters/agy_runtime.py",
    "bridges/agy-bridge/server.py",
    "bridges/claude-p-bridge/server.py",
)
_CLIENT_NAMES = re.compile(r"\b(?:hermes|droid|claw|openkodo)\b", re.IGNORECASE)
_HIGHER_LAYERS = {"adapters", "bridges"}
_IO_MODULES = {"os", "subprocess", "socket", "pathlib"}
_DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


class _BaselineEntry(TypedDict):
    path: str
    loc: int


class _BaselineManifest(TypedDict):
    base_revision: str
    files: list[_BaselineEntry]


def _module_name(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".")


@pytest.fixture(scope="module")
def module_sources() -> dict[str, bytes]:
    paths = _CHECKED_MODULES
    if (_ROOT / _OPTIONAL_TAIL).exists():
        paths += (_OPTIONAL_TAIL,)
    return {path: (_ROOT / path).read_bytes() for path in paths}


@pytest.fixture(scope="module")
def module_trees(module_sources: dict[str, bytes]) -> dict[str, ast.Module]:
    return {path: ast.parse(source, filename=path) for path, source in module_sources.items()}


def _imports(tree: ast.Module, path: str) -> Iterator[tuple[int, str]]:
    package = _module_name(path).rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level + (node.module or "")
            source = resolve_name(prefix, package)
            yield node.lineno, source
            for alias in node.names:
                yield node.lineno, f"{source}.{alias.name}"


def _docstrings(tree: ast.Module) -> set[ast.Constant]:
    docstrings: set[ast.Constant] = set()
    for node in ast.walk(tree):
        if isinstance(node, _DOCSTRING_OWNERS) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                if isinstance(first.value.value, str):
                    docstrings.add(first.value)
    return docstrings


def _client_references(tree: ast.Module) -> Iterator[tuple[int, str]]:
    docstrings = _docstrings(tree)
    for node in ast.walk(tree):
        if node in docstrings:
            continue
        # AST string fields cover literals, names, attributes, and import aliases.
        for _, field in ast.iter_fields(node):
            values = field if isinstance(field, list) else (field,)
            for value in values:
                if isinstance(value, str) and (match := _CLIENT_NAMES.search(value)):
                    yield getattr(node, "lineno", 0), match.group()


def test_core_does_not_import_higher_layers(module_trees: dict[str, ast.Module]) -> None:
    violations = sorted({
        f"{path}:{line} imports {name}"
        for path, tree in module_trees.items()
        for line, name in _imports(tree, path)
        if name.split(".", 1)[0] in _HIGHER_LAYERS
    })
    assert not violations, "\n".join(violations)


def test_no_client_names_in_executable_ast(module_trees: dict[str, ast.Module]) -> None:
    # W8 owns the historical docstring. Audit executable AST here throughout the rollout.
    source = (_ROOT / _TOOL_EMULATION).read_bytes()
    trees = {**module_trees, _TOOL_EMULATION: ast.parse(source, filename=_TOOL_EMULATION)}
    violations = [
        f"{path}:{line} references {name}"
        for path, tree in trees.items()
        for line, name in _client_references(tree)
    ]
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize("path", _PURE_MODULES)
def test_pure_modules_do_not_use_io(path: str, module_trees: dict[str, ast.Module]) -> None:
    tree = module_trees[path]
    violations = {
        f"{path}:{line} imports {name}"
        for line, name in _imports(tree, path)
        if name.split(".", 1)[0] in _IO_MODULES
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        if (isinstance(target, ast.Name) and target.id == "open") or (
            isinstance(target, ast.Attribute) and target.attr == "open"
        ):
            violations.add(f"{path}:{node.lineno} calls open")
    assert not violations, "\n".join(sorted(violations))


def test_core_import_graph_is_acyclic(module_trees: dict[str, ast.Module]) -> None:
    modules = {_module_name(path) for path in module_trees}
    graph = {
        _module_name(path): sorted({name for _, name in _imports(tree, path) if name in modules})
        for path, tree in module_trees.items()
    }
    assert len(tuple(TopologicalSorter(graph).static_order())) == len(modules)


def test_core_module_size_limits(module_sources: dict[str, bytes]) -> None:
    violations = [
        f"{path}: {lines} LOC exceeds 300"
        for path, source in module_sources.items()
        if (lines := len(source.splitlines())) > 300
    ]
    assert not violations, "\n".join(violations)


@pytest.fixture(scope="module")
def monolith_budgets() -> dict[str, int]:
    if _BASELINE.exists():
        baseline = cast(_BaselineManifest, json.loads(_BASELINE.read_bytes()))
        assert baseline["base_revision"] == _BASE_REVISION
        return {entry["path"]: entry["loc"] for entry in baseline["files"]}
    return {
        path: len(subprocess.check_output(["git", "show", f"{_BASE_REVISION}:{path}"], cwd=_ROOT).splitlines())
        for path in _MONOLITHS
    }


@pytest.mark.parametrize("path", _MONOLITHS)
def test_legacy_monolith_does_not_grow(path: str, monolith_budgets: dict[str, int]) -> None:
    baseline = monolith_budgets[path]
    current = len((_ROOT / path).read_bytes().splitlines())
    assert current <= baseline, f"{path}: {baseline} -> {current} LOC (growth {current - baseline:+d})"
