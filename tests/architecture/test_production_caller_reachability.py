"""W27: отсутствие производственных ссылок и динамических загрузок пула."""

from __future__ import annotations

import ast
import os
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

_EXCLUDED = frozenset({
    "tests/architecture/test_no_local_account_pool.py",
    "tests/architecture/test_production_caller_reachability.py",
})


def _walk_error(error: OSError) -> None:
    raise error


def _production_files(root: Path) -> Iterator[Path]:
    for directory, subdirs, names in os.walk(root, onerror=_walk_error):
        subdirs[:] = sorted(
            name for name in subdirs if name not in {".git", ".ai-team"}
        )
        for name in sorted(names):
            path = Path(directory) / name
            relative = path.relative_to(root)
            if relative.as_posix() in _EXCLUDED or _is_test(relative):
                continue
            if path.suffix == ".py" or name == "pyproject.toml":
                yield path


def _is_test(relative: Path) -> bool:
    return (
        any(part in {"tests", "test"} for part in relative.parts[:-1])
        or relative.name.startswith("test_")
        or relative.name.endswith("_test.py")
        or relative.name == "conftest.py"
    )


def _mentions_pool(value: str) -> bool:
    return "accountpool" in re.sub(r"[^a-z0-9]", "", value.lower())


def _literal_text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _literal_text(node.left) + _literal_text(node.right)
    if isinstance(node, ast.JoinedStr):
        return "".join(_literal_text(part) for part in node.values)
    if isinstance(node, ast.FormattedValue):
        return _literal_text(node.value)
    return ""


def _node_text(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.alias):
        return node.name
    if isinstance(node, ast.ImportFrom):
        return node.module or ""
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return node.name
    return _literal_text(node)


def _metadata_text(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in cast(dict[str, object], value).items():
            yield key
            yield from _metadata_text(child)
    elif isinstance(value, list):
        for child in cast(list[object], value):
            yield from _metadata_text(child)


def _python_references(source: bytes, relative: Path) -> tuple[str, ...]:
    tree = ast.parse(source, filename=str(relative))
    return tuple(
        f"{relative}:{getattr(node, 'lineno', 0)}: production pool reference"
        for node in ast.walk(tree) if _mentions_pool(_node_text(node))
    )


def scan_production_callers(root: Path) -> tuple[str, ...]:
    violations: list[str] = []
    for path in _production_files(root):
        relative = path.relative_to(root)
        if path.suffix == ".py":
            violations.extend(_python_references(path.read_bytes(), relative))
            continue
        metadata = tomllib.loads(path.read_text(encoding="utf-8"))
        if any(_mentions_pool(text) for text in _metadata_text(metadata)):
            violations.append(f"{relative}: packaging pool reference")
    return tuple(sorted(set(violations)))


def assert_no_production_callers(root: Path) -> None:
    violations = scan_production_callers(root)
    assert not violations, "\n".join(violations)


def test_no_production_callers() -> None:
    assert_no_production_callers(Path(__file__).resolve().parents[2])


@pytest.mark.parametrize(
    "source",
    [
        "from agy_runtime.account_pool import AccountPool as Pool\nPool()\n",
        "import legacy\nlegacy.AccountPoolConfig()\n",
        "import importlib as loader\nloader.import_module('muse_runtime.account_pool')\n",
        "__import__('agy_runtime.' + 'account_' + 'pool')\n",
        "getattr(module, 'Account' + 'Pool')()\n",
        "module_name = f\"agy_runtime.{'account_'}{'pool'}\"\n",
        "module_name = 'agy_runtime.account_pool'\n",
        "exports = ['AccountPoolConfig']\n",
        "module_name = '\\x61ccount_pool'\n",
    ],
)
def test_scanner_rejects_static_and_dynamic_references(
    tmp_path: Path, source: str,
) -> None:
    _ = (tmp_path / "worker.py").write_text(source, encoding="utf-8")
    with pytest.raises(AssertionError, match="production pool reference"):
        assert_no_production_callers(tmp_path)


@pytest.mark.parametrize(
    "metadata",
    [
        '[project.scripts]\nworker = "agy_runtime.account_pool:AccountPool"\n',
        '[project.entry-points."bridge.plugins"]\npool = "muse_runtime.account_pool:load"\n',
        '[tool.setuptools.package-data]\nbridge = ["**/account_pool.py"]\n',
        '[tool.setuptools.packages.find]\ninclude = ["*.account_pool"]\n',
        '[project.entry-points."AccountPool"]\nworker = "safe.module:main"\n',
    ],
)
def test_scanner_rejects_packaging_references(
    tmp_path: Path, metadata: str,
) -> None:
    _ = (tmp_path / "pyproject.toml").write_text(metadata, encoding="utf-8")
    with pytest.raises(AssertionError, match="packaging pool reference"):
        assert_no_production_callers(tmp_path)


def test_unrelated_loader_and_historical_tests_are_allowed(tmp_path: Path) -> None:
    _ = (tmp_path / "worker.py").write_text(
        "import importlib\nimportlib.import_module('safe.module')\n",
        encoding="utf-8",
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    _ = (tests / "test_history.py").write_text("AccountPool()\n", encoding="utf-8")
    assert_no_production_callers(tmp_path)


def test_invalid_production_syntax_is_not_silently_skipped(tmp_path: Path) -> None:
    _ = (tmp_path / "worker.py").write_text("def broken(\n", encoding="utf-8")
    with pytest.raises(SyntaxError):
        assert_no_production_callers(tmp_path)
