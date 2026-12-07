# pyright: reportMissingImports=false
"""Repo-local architectural gate for the runtime-state decomposition (RW-001)."""
from __future__ import annotations

import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from runtime_state_ast import (
    check_alias_env_access,
    check_dag_acyclic,
    check_external_state_mutation,
    check_forbidden_imports,
    check_module_caps,
)

BASE_REVISION = "8cc0b9b850d57eeae8ee1249e13fa46ce4bc9842"
BASELINE_MONOLITH = ("tests/docker_launcher/test_launch_and_cleanup.py", 309)
CATEGORIES = frozenset({"product", "test", "docs"})
FORBIDDEN = frozenset(
    {"bridges", "adapters", "os.environ", "subprocess", "sqlite3", "httpx", "fastapi"}
)

PRODUCT_BUDGETS: tuple[tuple[str, int, str], ...] = (
    ("tests/docker_launcher/test_launch_and_cleanup.py", 278, "test"),
    ("AGENTS.md", 100, "docs"),
    ("bundle_sources.py", 200, "product"),
    ("deploy.py", 200, "product"),
    ("state_profile.py", 120, "product"),
    ("state_runtime.py", 200, "product"),
    ("runtime_state/__init__.py", 20, "product"),
    ("runtime_state/config.py", 200, "product"),
    ("runtime_state/contracts.py", 200, "product"),
    ("runtime_state/fd_walk.py", 200, "product"),
    ("runtime_state/filesystem.py", 200, "product"),
    ("runtime_state/layout.py", 200, "product"),
    ("runtime_state/selection.py", 150, "product"),
    ("runtime_state/launch.py", 250, "product"),
    ("tests/architecture/runtime_state_ast.py", 300, "test"),
    ("tests/architecture/test_runtime_state_architecture.py", 300, "test"),
    ("tests/runtime_state/test_config.py", 300, "test"),
    ("tests/runtime_state/test_contracts.py", 300, "test"),
    ("tests/runtime_state/test_fd_walk.py", 300, "test"),
    ("tests/runtime_state/test_filesystem.py", 300, "test"),
    ("tests/runtime_state/test_layout.py", 300, "test"),
    ("tests/runtime_state/test_selection.py", 300, "test"),
    ("tests/runtime_state/test_launch.py", 300, "test"),
    ("tests/runtime_state/test_state_runtime.py", 300, "test"),
    ("tests/runtime_state/test_state_profile.py", 300, "test"),
    ("tests/runtime_state/test_facade.py", 300, "test"),
    ("tests/runtime_state/test_package_api.py", 300, "test"),
    ("tests/docker_launcher/test_bundle_sources.py", 300, "test"),
    ("tests/docker_launcher/test_deploy.py", 300, "test"),
    ("docs/runtime-state.md", 300, "docs"),
)

# card -> successor cards (edges); W3-Z is the single integration sink.
WAVE_DAG: dict[str, tuple[str, ...]] = {
    "W0-A": ("W0-B", "W1-A"),
    "W0-B": ("W1-B", "W1-C", "W1-D"),
    "W1-A": ("W1-B", "W1-C", "W1-D"),
    "W1-B": ("W2-A", "W2-B"),
    "W1-C": ("W2-A",),
    "W1-D": ("W2-A", "W2-C"),
    "W2-A": ("W2-C", "W2-D"),
    "W2-B": ("W2-D",),
    "W2-C": ("W2-E",),
    "W2-D": ("W2-E", "W2-F"),
    "W2-E": ("W3-A",),
    "W2-F": ("W3-A",),
    "W3-A": ("W3-B", "W3-C"),
    "W3-B": ("W3-Z",),
    "W3-C": ("W3-Z",),
    "W3-Z": (),
}

# card -> indices into PRODUCT_BUDGETS (each index owned by exactly one card).
WAVE_TARGETS: dict[str, tuple[int, ...]] = {
    "W0-A": (14, 15),
    "W0-B": (0,),
    "W1-A": (6,),
    "W1-B": (8, 17),
    "W1-C": (7, 16),
    "W1-D": (9, 18),
    "W2-A": (10, 19),
    "W2-B": (11, 20),
    "W2-C": (12, 21),
    "W2-D": (13, 22),
    "W2-E": (5, 23),
    "W2-F": (4, 24),
    "W3-A": (25, 26),
    "W3-B": (2, 27),
    "W3-C": (3, 28),
    "W3-Z": (1, 29),
}


def _write(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _selftest_module_caps(tmp_path: Path) -> None:
    cases = (
        ("lines.py", "\n" * 301, "MODULE_LINES"),
        ("long.py", "def f():\n" + "    pass\n" * 41, "FUNCTION_LINES"),
        ("args.py", "def f(a, b, c, d, e, *, f): pass\n", "FUNCTION_ARGS"),
        ("cc.py", "def f():\n" + "    if True: pass\n" * 10, "FUNCTION_CC"),
    )
    for name, source, rule in cases:
        path = _write(tmp_path, name, source)
        assert rule in {item.rule for item in check_module_caps(path)}


def _selftest_imports(tmp_path: Path) -> None:
    path = _write(
        tmp_path, "runtime_state/contracts.py",
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    from bridges import client\n"
        "def f():\n    import adapters.inner\n"
        "from os import environ\n",
    )
    assert {"adapters.inner", "bridges", "os.environ"} <= {
        v.detail for v in check_forbidden_imports(path, FORBIDDEN)
    }
    for source in (
        "__import__('bridges')\n",
        "import importlib\nimportlib.import_module('bridges')\n",
        "from importlib import import_module as load\nload('bridges')\n",
    ):
        found = check_forbidden_imports(_write(tmp_path, "dyn.py", source), FORBIDDEN)
        assert {item.rule for item in found} == {"UNKNOWN_IMPORT"}


def _selftest_state_access(tmp_path: Path) -> None:
    for source in (
        "import os\nenv = os.environ\nvalue = env['HOME']\n",
        "import os as system\nsystem.environ.get('HOME')\n",
        "from os import environ as env\nvalue = env.get('HOME')\n",
    ):
        assert check_alias_env_access(_write(tmp_path, "runtime_state/svc.py", source))
    allowed = _write(tmp_path, "runtime_state/config.py", "import os\nx = os.environ\n")
    assert check_alias_env_access(allowed) == []
    for source in (
        "obj._fds = {}\n",
        "obj._fds.clear()\n",
        "import runtime_state as state\nstate._cache['x'] = 1\n",
        "obj._fds['x'] += 1\n",
        "del obj._fds['x']\n",
    ):
        assert check_external_state_mutation(_write(tmp_path, "consumer.py", source))
    owner = _write(tmp_path, "runtime_state/fd_walk.py", "obj._fds.clear()\n")
    assert check_external_state_mutation(owner) == []


def test_oracle_selftest_catches_all_violations(tmp_path: Path) -> None:
    _selftest_module_caps(tmp_path)
    _selftest_imports(tmp_path)
    _selftest_state_access(tmp_path)
    assert check_dag_acyclic({"a": ["b"], "b": ["a"]}) == ["a", "b"]
    assert check_dag_acyclic({"a": ["b"], "b": []}) == []


def _assert_budget_table() -> None:
    paths = [path for path, _, _ in PRODUCT_BUDGETS]
    assert len(PRODUCT_BUDGETS) == 30
    assert len(set(paths)) == 30
    assert PRODUCT_BUDGETS[0] == (BASELINE_MONOLITH[0], 278, "test")
    for path, budget, category in PRODUCT_BUDGETS:
        assert budget > 0 and category in CATEGORIES, path
        assert not Path(path).is_absolute(), path


def _assert_wave_targets() -> None:
    assert set(WAVE_TARGETS) == set(WAVE_DAG)
    assert len(WAVE_TARGETS) == 16
    assert all(card.startswith(("W0-", "W1-", "W2-", "W3-")) for card in WAVE_TARGETS)
    assert all(0 < len(cards) <= 2 for cards in WAVE_TARGETS.values())
    indices = [index for cards in WAVE_TARGETS.values() for index in cards]
    assert sorted(indices) == list(range(len(PRODUCT_BUDGETS)))
    paths = [PRODUCT_BUDGETS[index][0] for index in indices]
    assert len(set(paths)) == 30


def _reachable(edges: dict[str, list[str]], start: str) -> set[str]:
    seen: set[str] = set()
    pending = [start]
    while pending:
        node = pending.pop()
        if node not in seen:
            seen.add(node)
            pending.extend(edges[node])
    return seen


def _assert_wave_dag() -> None:
    edges = {card: list(children) for card, children in WAVE_DAG.items()}
    assert len(edges) == 16
    assert all(child in edges for kids in edges.values() for child in kids)
    assert check_dag_acyclic(edges) == []
    assert sorted(card for card, kids in edges.items() if not kids) == ["W3-Z"]
    assert _reachable(edges, "W0-A") == set(edges)


def test_baseline_and_wave_plan() -> None:
    assert len(BASE_REVISION) == 40
    assert set(BASE_REVISION) <= set("0123456789abcdef")
    assert BASELINE_MONOLITH[1] == 309
    _assert_budget_table()
    _assert_wave_targets()
    _assert_wave_dag()


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _python_index(root: Path) -> dict[str, list[Path]]:
    index: dict[str, list[Path]] = {}
    for path in sorted(root.rglob("*.py")):
        parts = path.relative_to(root).parts
        hidden = any(p.startswith(".") or p == "node_modules" for p in parts)
        if path.is_file() and not hidden:
            index.setdefault(path.name, []).append(path)
    return index


def _resolve(root: Path, relative: str, index: dict[str, list[Path]]) -> Path | None:
    direct = root / relative
    if direct.is_file():
        return direct
    matches = index.get(Path(relative).name, [])
    if len(matches) == 1:
        return matches[0]
    parent = Path(relative).parent.name
    narrowed = [path for path in matches if path.parent.name == parent]
    return narrowed[0] if len(narrowed) == 1 else None


def _assert_python_file(path: Path, budget: int, category: str) -> None:
    violations = check_module_caps(path, budget)
    if category == "test":
        violations = [item for item in violations if item.rule == "MODULE_LINES"]
    assert violations == [], f"{path}: {violations}"
    assert check_alias_env_access(path) == [], str(path)
    assert check_external_state_mutation(path) == [], str(path)
    if path.name in {"contracts.py", "layout.py"} and "runtime_state" in path.parts:
        assert check_forbidden_imports(path, FORBIDDEN) == [], str(path)


def _assert_monolith(root: Path, index: dict[str, list[Path]]) -> None:
    relative, ceiling = BASELINE_MONOLITH
    path = _resolve(root, relative, index)
    assert path is not None, f"missing baseline monolith: {relative}"
    lines = len(path.read_text(encoding="utf-8").splitlines())
    assert lines <= ceiling, f"{relative}: {lines} > {ceiling}"


def test_runtime_state_cumulative_ast_invariants() -> None:
    root = _repository_root()
    index = _python_index(root)
    for relative, budget, category in PRODUCT_BUDGETS:
        path = _resolve(root, relative, index)
        if category == "product":
            assert path is not None, f"missing product module: {relative}"
        if path is not None and path.suffix == ".py":
            _assert_python_file(path, budget, category)
    _assert_monolith(root, index)
