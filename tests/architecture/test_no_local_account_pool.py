"""Архитектурный запрет локальных пулов учётных записей."""

from __future__ import annotations

import ast
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

_EXCLUDED = frozenset({
    "tests/architecture/test_no_local_account_pool.py",
    "tests/architecture/test_production_caller_reachability.py",
})
_SYMBOLS = frozenset({"AccountPool", "AccountPoolConfig"})


def _walk_error(error: OSError) -> None:
    raise error


def _files(root: Path) -> Iterator[Path]:
    for directory, subdirs, names in os.walk(root, onerror=_walk_error):
        subdirs[:] = sorted(
            name for name in subdirs if name not in {".git", ".ai-team"}
        )
        for name in sorted(names):
            path = Path(directory) / name
            if path.relative_to(root).as_posix() not in _EXCLUDED:
                yield path


def _is_test(relative: Path) -> bool:
    return (
        any(part in {"tests", "test"} for part in relative.parts[:-1])
        or relative.name.startswith("test_")
        or relative.name.endswith("_test.py")
        or relative.name == "conftest.py"
    )


def _forbidden_name(name: str) -> bool:
    return any(
        part in _SYMBOLS or part == "account_pool"
        for part in name.split(".")
    )


def _forbidden_node(node: ast.AST) -> bool:
    if isinstance(node, ast.alias):
        return _forbidden_name(node.name)
    if isinstance(node, ast.ImportFrom):
        return _forbidden_name(node.module or "")
    if isinstance(node, ast.Call):
        target = node.func
        if isinstance(target, ast.Name):
            return target.id in _SYMBOLS
        if isinstance(target, ast.Attribute):
            return target.attr in _SYMBOLS
    return False


def scan_local_account_pools(root: Path) -> tuple[str, ...]:
    violations: list[str] = []
    for path in _files(root):
        relative = path.relative_to(root)
        if path.name == "account_pool.py" and relative.parts[0] in {
            "bridges", "core", "adapters",
        }:
            violations.append(f"{relative}: forbidden account_pool.py")
        if path.suffix != ".py" or _is_test(relative):
            continue
        tree = ast.parse(path.read_bytes(), filename=str(relative))
        for node in ast.walk(tree):
            if _forbidden_node(node):
                line = getattr(node, "lineno", 0)
                violations.append(f"{relative}:{line}: forbidden pool caller")
    return tuple(sorted(violations))


def assert_no_local_account_pools(root: Path) -> None:
    violations = scan_local_account_pools(root)
    assert not violations, "\n".join(violations)


def test_no_local_account_pools() -> None:
    assert_no_local_account_pools(Path(__file__).resolve().parents[2])


def test_scanner_rejects_file_and_constructor(tmp_path: Path) -> None:
    pool = tmp_path / "bridges" / "example" / "account_pool.py"
    pool.parent.mkdir(parents=True)
    _ = pool.write_text("# Синтетический запрещённый модуль.\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="forbidden account_pool.py"):
        assert_no_local_account_pools(tmp_path)
    pool.unlink()
    caller = tmp_path / "worker.py"
    _ = caller.write_text("pool = AccountPool()\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="forbidden pool caller"):
        assert_no_local_account_pools(tmp_path)


@pytest.mark.parametrize(
    "source",
    [
        "from legacy import AccountPool as Pool\nPool()\n",
        "from legacy import AccountPoolConfig as Config\n",
        "import agy_runtime.account_pool as pool\n",
        "import legacy\nlegacy.AccountPoolConfig()\n",
    ],
)
def test_scanner_rejects_imports_and_attributes(
    tmp_path: Path, source: str,
) -> None:
    _ = (tmp_path / "worker.py").write_text(source, encoding="utf-8")
    with pytest.raises(AssertionError, match="forbidden pool caller"):
        assert_no_local_account_pools(tmp_path)


def test_test_callers_are_exempt_but_pool_files_are_not(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    _ = (tests / "test_old.py").write_text("AccountPool()\n", encoding="utf-8")
    assert_no_local_account_pools(tmp_path)
    pool = tmp_path / "core" / "tests" / "account_pool.py"
    pool.parent.mkdir(parents=True)
    _ = pool.write_text("", encoding="utf-8")
    with pytest.raises(AssertionError, match="forbidden account_pool.py"):
        assert_no_local_account_pools(tmp_path)
