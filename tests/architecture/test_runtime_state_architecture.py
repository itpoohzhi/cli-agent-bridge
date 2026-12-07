# pyright: reportMissingImports=false
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import cast

import pytest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from runtime_state_ast import (
    check_alias_env_access,
    check_dag_acyclic,
    check_external_state_mutation,
    check_forbidden_imports,
    check_module_caps,
)

RUN_DIR = Path("/tmp/cel-runs/agy-hot-session-resume-fix")
BASE_REVISION = "8cc0b9b850d57eeae8ee1249e13fa46ce4bc9842"
FORBIDDEN = frozenset(
    {"bridges", "adapters", "os.environ", "subprocess", "sqlite3", "httpx", "fastapi"}
)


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
        path = _write(tmp_path, "dynamic.py", source)
        assert {item.rule for item in check_forbidden_imports(path, FORBIDDEN)} == {
            "UNKNOWN_IMPORT"
        }


def test_oracle_selftest_catches_all_violations(tmp_path: Path) -> None:
    _selftest_module_caps(tmp_path)
    _selftest_imports(tmp_path)
    _selftest_state_access(tmp_path)
    assert check_dag_acyclic({"a": ["b"], "b": ["a"]}) == ["a", "b"]
    assert check_dag_acyclic({"a": ["b"], "b": []}) == []


def _selftest_state_access(tmp_path: Path) -> None:
    for source in (
        "import os\nenv = os.environ\nvalue = env['HOME']\n",
        "import os as system\nsystem.environ.get('HOME')\n",
        "from os import environ as env\nvalue = env.get('HOME')\n",
    ):
        path = _write(tmp_path, "runtime_state/service.py", source)
        assert check_alias_env_access(path)
    path = _write(tmp_path, "runtime_state/config.py", "import os\nx = os.environ\n")
    assert check_alias_env_access(path) == []
    for source in (
        "obj._fds = {}\n",
        "obj._fds.clear()\n",
        "import runtime_state as state\nstate._cache['x'] = 1\n",
        "obj._fds['x'] += 1\n",
        "del obj._fds['x']\n",
    ):
        path = _write(tmp_path, "consumer.py", source)
        assert check_external_state_mutation(path)
    path = _write(tmp_path, "runtime_state/fd_walk.py", "obj._fds.clear()\n")
    assert check_external_state_mutation(path) == []


def _mapping(value: object) -> dict[str, object]:
    assert isinstance(value, dict), f"Expected object, got {type(value).__name__}"
    return cast("dict[str, object]", value)


def _sequence(value: object) -> list[object]:
    assert isinstance(value, list), f"Expected array, got {type(value).__name__}"
    return cast("list[object]", value)


def _text(value: object) -> str:
    assert isinstance(value, str)
    return value


def _integer(value: object) -> int:
    assert isinstance(value, int) and not isinstance(value, bool)
    return value


def _load(name: str) -> dict[str, object]:
    if not RUN_DIR.exists():
        pytest.skip("run-dir not present")
    value: object = json.loads((RUN_DIR / "architecture" / name).read_text("utf-8"))
    return _mapping(value)


def _cards(packet: dict[str, object]) -> list[dict[str, object]]:
    plan = packet["wave_plan"]
    if isinstance(plan, dict):
        plan = _mapping(plan)["cards"]
    return [_mapping(card) for card in _sequence(plan)]


def _paths(card: dict[str, object]) -> list[str]:
    return [_text(path) for path in _sequence(card["target_files"])]


def _edges(cards: list[dict[str, object]]) -> dict[str, list[str]]:
    identifiers = {_text(card["id"]) for card in cards}
    edges: dict[str, list[str]] = {identifier: [] for identifier in identifiers}
    for card in cards:
        identifier = _text(card["id"])
        dependencies = card.get("depends_on", card.get("dependencies"))
        assert dependencies is not None, f"Missing dependencies for {identifier}"
        for dependency in _sequence(dependencies):
            parent = _text(dependency)
            assert parent in identifiers, f"Unknown dependency: {parent}"
            edges[parent].append(identifier)
    return edges


def _records(value: object) -> list[dict[str, object]]:
    if isinstance(value, list):
        return [_mapping(item) for item in _sequence(value)]
    records: list[dict[str, object]] = []
    for path, metadata in _mapping(value).items():
        record = dict(_mapping(metadata))
        record.setdefault("path", path)
        records.append(record)
    return records


def _record_path(record: dict[str, object]) -> str:
    value = record.get("path", record.get("file"))
    assert value is not None, f"Missing path: {record}"
    return _text(value)


def _baseline_records(baseline: dict[str, object]) -> list[dict[str, object]]:
    for key in ("monoliths", "files", "product_files"):
        if key in baseline:
            return _records(baseline[key])
    return _records(baseline)


def _assert_wave_cards(cards: list[dict[str, object]]) -> None:
    assert len(cards) == 16
    assert all(card["id"] == card["wave_id"] for card in cards)
    assert all(len(_paths(card)) <= 2 for card in cards)
    assert sum(_integer(card["context_line_budget"]) for card in cards) == 3857


def _assert_wave_dag(cards: list[dict[str, object]]) -> None:
    edges = _edges(cards)
    assert check_dag_acyclic(edges) == []
    assert [node for node in sorted(edges) if not edges[node]] == ["W3-Z"]


def _assert_wave_plan(cards: list[dict[str, object]]) -> None:
    _assert_wave_cards(cards)
    paths = [path for card in cards for path in _paths(card)]
    assert len(paths) == len(set(paths)) == 30
    _assert_wave_dag(cards)


def _assert_launch_record(
    records: list[dict[str, object]], expected: dict[str, int],
) -> None:
    matches = [
        record for record in records
        if Path(_record_path(record)).name == "test_launch_and_cleanup.py"
    ]
    assert len(matches) == 1
    for key, value in expected.items():
        assert matches[0][key] == value


def test_baseline_and_wave_plan() -> None:
    packet = _load("architecture-packet.json")
    baseline = _load("baseline-monoliths.json")
    modularity = _mapping(packet["modularity"])
    assert modularity["base_revision"] == BASE_REVISION
    assert baseline["base_revision"] == BASE_REVISION
    _assert_wave_plan(_cards(packet))
    _assert_launch_record(_baseline_records(baseline), {"lines": 309})
    _assert_launch_record(
        _product_records(packet), {"base_line_count": 309, "delta_max": 0},
    )


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _product_records(packet: dict[str, object]) -> list[dict[str, object]]:
    modularity = _mapping(packet["modularity"])
    records = _records(modularity["product_files"])
    assert len(records) == 30
    assert len({_record_path(record) for record in records}) == 30
    return records


def _assert_single_product_record(root: Path, record: dict[str, object]) -> None:
    relative = _record_path(record)
    path = root / relative
    if not path.is_file() or path.suffix != ".py":
        return
    budget = _integer(
        record.get("file_line_budget")
        or record.get("planned_line_count_max")
        or record.get("base_line_count")
    )
    if record.get("category") == "test":
        assert [
            v for v in check_module_caps(path, budget) if v.rule == "MODULE_LINES"
        ] == [], relative
    else:
        assert check_module_caps(path, budget) == [], relative
    assert check_alias_env_access(path) == [], relative
    assert check_external_state_mutation(path) == [], relative
    if path.name in {"contracts.py", "layout.py"} and "runtime_state" in path.parts:
        assert check_forbidden_imports(path, FORBIDDEN) == [], relative


def test_runtime_state_cumulative_ast_invariants() -> None:
    packet = _load("architecture-packet.json")
    root = _repository_root()
    records = _product_records(packet)
    targets = {path for card in _cards(packet) for path in _paths(card)}
    assert targets == {_record_path(record) for record in records}
    for record in records:
        _assert_single_product_record(root, record)
    _check_launch_budget(root, targets)


def _check_launch_budget(root: Path, targets: set[str]) -> None:
    candidates = {
        root / path for path in targets
        if Path(path).name == "test_launch_and_cleanup.py"
    }
    candidates.update(root.rglob("test_launch_and_cleanup.py"))
    for path in sorted(candidates):
        if path.is_file():
            assert len(path.read_text(encoding="utf-8").splitlines()) <= 309, str(path)
