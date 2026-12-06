"""Мутационные проверки M-MOD на независимых временных Git-репозиториях."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import check_exec_profile_modularity as checker


SCRIPT = Path(checker.__file__).resolve()

def run_git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, str, Path, Path]:
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-q")
    run_git(root, "config", "user.name", "Modularity Test")
    run_git(root, "config", "user.email", "test@example.invalid")
    (root / "legacy.py").write_text("# baseline\n" * 301)
    run_git(root, "add", "legacy.py")
    run_git(root, "commit", "-qm", "fixture")
    base = run_git(root, "rev-parse", "HEAD")
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"files": [{"path": "legacy.py", "line_count": 301}]}))
    packet = tmp_path / "packet.json"
    payload = {
        "modularity": {
            "baseline_ref": {"sha256": hashlib.sha256(baseline.read_bytes()).hexdigest()},
            "state_owners": {"ExecProfileService": ["_leases"]},
            "boundaries": {"domain": ["core/exec_profile_policy.py"]},
        },
        "wave_plan": [
            {"id": "W0", "depends_on": [], "target_files": ["core/exec_profile_policy.py", "legacy.py"],
             "file_line_budget": {"core/exec_profile_policy.py": 260, "legacy.py": "delta<=0,facade<=5"}},
            {"id": "W1", "depends_on": ["W0"], "target_files": ["core/exec_profile_types.py"],
             "file_line_budget": {"core/exec_profile_types.py": 260}},
        ],
    }
    packet.write_text(json.dumps(payload))
    return root, base, packet, baseline

def invoke(repository: tuple[Path, str, Path, Path], phase: str = "code") -> subprocess.CompletedProcess[str]:
    root, base, packet, baseline = repository
    return subprocess.run([sys.executable, str(SCRIPT), "--phase", phase, "--base", base,
                           "--repo-root", str(root), "--packet", str(packet),
                           "--baseline", str(baseline)], capture_output=True, text=True)

def write(root: Path, source: str, path: str = "core/exec_profile_policy.py") -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source)

def assert_failed(result: subprocess.CompletedProcess[str], marker: str) -> None:
    assert result.returncode != 0, result.stdout
    report = json.loads(result.stdout)
    assert report["status"] == "FAIL"
    assert marker in str(report["violations"])


@pytest.mark.parametrize("phase", ["plan", "code"])
def test_pass(repository: tuple[Path, str, Path, Path], phase: str) -> None:
    write(repository[0], "def resolve(value: int) -> int:\n    return value\n")
    result = invoke(repository, phase)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"status": "PASS", "phase": phase, "violations": []}


@pytest.mark.parametrize(("source", "marker"), [
    ("# extra\n" * 301, "file lines"),
    ("def long():\n" + "    pass\n" * 40, "function lines"),
    ("def many(a, b, c, d, e, f):\n    pass\n", "arguments"),
    ("def many(a, /, b, c, *, d, e, f):\n    pass\n", "arguments"),
    ("def branches(x):\n" + "    if x: pass\n" * 10, "C901"),
    ("import os\n", "I3"),
    ("from os import environ\n", "I3"),
    ("STATE = {}\n", "I4"),
    ("from typing import Final\nSTATE: Final = {}\n", "I4"),
    ("import threading\nSTATE = threading.Lock()\n", "I4"),
    ("if True:\n    STATE = list()\n", "I4"),
    ("def broken(:\n", "syntax"),
])
def test_mutations(repository: tuple[Path, str, Path, Path], source: str, marker: str) -> None:
    write(repository[0], source)
    assert_failed(invoke(repository), marker)

def test_monolith_growth(repository: tuple[Path, str, Path, Path]) -> None:
    with (repository[0] / "legacy.py").open("a") as stream:
        stream.write("VALUE = 1\n")
    assert_failed(invoke(repository), "I2")

def test_monolith_changed_function(repository: tuple[Path, str, Path, Path]) -> None:
    (repository[0] / "legacy.py").write_text("def oversized():\n" + "    pass\n" * 41)
    assert_failed(invoke(repository), "function lines")

def test_unchanged_legacy_function(repository: tuple[Path, str, Path, Path]) -> None:
    root = repository[0]
    (root / "legacy.py").write_text("def unchanged():\n" + "    pass\n" * 41 + "# end\n")
    run_git(root, "add", "legacy.py")
    run_git(root, "commit", "-qm", "long legacy function")
    updated = (root, run_git(root, "rev-parse", "HEAD"), repository[2], repository[3])
    (root / "legacy.py").write_text("def unchanged():\n" + "    pass\n" * 41)
    assert invoke(updated).returncode == 0


@pytest.mark.parametrize("path", ["outside.py", "tests/outside.py", "core/unplanned.txt"])
def test_scope(repository: tuple[Path, str, Path, Path], path: str) -> None:
    write(repository[0], "VALUE = 1\n", path)
    assert_failed(invoke(repository), "I5")

def test_cycle(repository: tuple[Path, str, Path, Path]) -> None:
    write(repository[0], "from . import exec_profile_types\n")
    write(repository[0], "from core.exec_profile_policy import resolve\n", "core/exec_profile_types.py")
    assert_failed(invoke(repository), "cycle")

def test_baseline_digest(repository: tuple[Path, str, Path, Path]) -> None:
    repository[3].write_text('{"files": []}')
    for phase in ("plan", "code"):
        assert_failed(invoke(repository, phase), "SHA-256")


@pytest.mark.parametrize("mutation", ["cycle", "missing", "budget", "duplicate", "owners", "boundaries", "three"])
def test_plan_mutations(repository: tuple[Path, str, Path, Path], mutation: str) -> None:
    packet = repository[2]
    payload = json.loads(packet.read_text())
    card = payload["wave_plan"][0]
    if mutation == "cycle":
        card["depends_on"] = ["W1"]
    elif mutation == "missing":
        card["depends_on"] = ["absent"]
    elif mutation == "budget":
        card["file_line_budget"]["legacy.py"] = 301
    elif mutation == "duplicate":
        payload["wave_plan"][1]["target_files"] = ["legacy.py"]
    elif mutation == "three":
        card["target_files"].append("third.py")
    else:
        payload["modularity"]["state_owners" if mutation == "owners" else mutation] = {}
    packet.write_text(json.dumps(payload))
    assert_failed(invoke(repository, "plan"), "")

def test_staged_and_worktree(repository: tuple[Path, str, Path, Path]) -> None:
    root = repository[0]
    write(root, "VALUE = 1\n")
    run_git(root, "add", "core/exec_profile_policy.py")
    write(root, "import os\n")
    assert_failed(invoke(repository), "I3")


def test_missing_file(repository: tuple[Path, str, Path, Path]) -> None:
    (repository[0] / "legacy.py").unlink()
    assert_failed(invoke(repository), "No such file")


def test_ignored_artifacts(repository: tuple[Path, str, Path, Path]) -> None:
    write(repository[0], "bad syntax", ".ai-team/artifact.py")
    assert invoke(repository).returncode == 0


def test_decorator_counts() -> None:
    source = "@decorator\ndef decorated():\n" + "    pass\n" * 39
    assert any("function lines" in error for error in checker.function_checks(ast.parse(source), ast.parse("")))


def test_self_modularity() -> None:
    for path, cap in ((SCRIPT, 260), (Path(__file__), 300)):
        source = path.read_text()
        assert len(source.splitlines()) <= cap
        assert checker.function_checks(ast.parse(source), ast.parse("")) == []


def test_immutable_constants(repository: tuple[Path, str, Path, Path]) -> None:
    write(repository[0], 'from types import MappingProxyType\nfrom typing import Final\n'
          'VALUES: Final = MappingProxyType({"name": (1, 2)})\n')
    assert invoke(repository).returncode == 0


def test_legacy_comment_changes_add_no_debt(repository: tuple[Path, str, Path, Path]) -> None:
    root = repository[0]
    original = "def existing():\n" + "    # old\n" * 40 + "    pass\n"
    (root / "legacy.py").write_text(original)
    run_git(root, "add", "legacy.py")
    run_git(root, "commit", "-qm", "legacy comments")
    updated = (root, run_git(root, "rev-parse", "HEAD"), repository[2], repository[3])
    (root / "legacy.py").write_text(original.replace("# old", "# new"))
    assert invoke(updated).returncode == 0


def test_nested_mutable_constant(repository: tuple[Path, str, Path, Path]) -> None:
    write(repository[0], 'from types import MappingProxyType\nSTATE = MappingProxyType({"value": []})\n')
    assert_failed(invoke(repository), "I4")


def test_invalid_manifest_shape(repository: tuple[Path, str, Path, Path]) -> None:
    repository[2].write_text('{"modularity": []}')
    assert_failed(invoke(repository, "plan"), "manifest")


def test_staged_only(repository: tuple[Path, str, Path, Path]) -> None:
    write(repository[0], "import os\n")
    run_git(repository[0], "add", "core/exec_profile_policy.py")
    assert_failed(invoke(repository), "I3")


@pytest.mark.parametrize("location", ["top", "nested", "fallback"])
def test_boundary_locations(repository: tuple[Path, str, Path, Path], location: str) -> None:
    payload = json.loads(repository[2].read_text())
    if location != "nested":
        payload["boundaries"] = payload["modularity"].pop("boundaries")
    if location == "fallback":
        payload["modularity"]["boundaries"] = payload["boundaries"]
        payload["boundaries"] = []
    repository[2].write_text(json.dumps(payload))
    assert invoke(repository, "plan").returncode == 0


@pytest.mark.parametrize("budget", ["delta<=1,facade<=5", "260", 0, -1, 301, True, 2.5, None])
def test_invalid_budgets(repository: tuple[Path, str, Path, Path], budget: object) -> None:
    payload = json.loads(repository[2].read_text())
    payload["wave_plan"][0]["file_line_budget"]["legacy.py"] = budget
    repository[2].write_text(json.dumps(payload))
    assert_failed(invoke(repository, "plan"), "budget")


def test_frozen_budget_requires_baseline(repository: tuple[Path, str, Path, Path]) -> None:
    payload = json.loads(repository[2].read_text())
    payload["wave_plan"][0]["file_line_budget"]["core/exec_profile_policy.py"] = "delta<=0,facade<=5"
    repository[2].write_text(json.dumps(payload))
    assert_failed(invoke(repository, "plan"), "budget")


@pytest.mark.parametrize("files", [{"legacy.py": 301}, [], [{"line_count": 301}],
                                  [{"path": "legacy.py"}, {"path": "legacy.py"}]])
def test_invalid_baseline_files(repository: tuple[Path, str, Path, Path], files: object) -> None:
    repository[3].write_text(json.dumps({"files": files}))
    payload = json.loads(repository[2].read_text())
    payload["modularity"]["baseline_ref"]["sha256"] = hashlib.sha256(repository[3].read_bytes()).hexdigest()
    repository[2].write_text(json.dumps(payload))
    assert_failed(invoke(repository, "plan"), "")


@pytest.mark.parametrize("source", ["VALUES = frozenset({1, 2})", "VALUES = frozenset()",
    "VALUES = frozenset({x for x in ()})", "VALUES = frozenset([x for x in ()])",
    "VALUES = tuple({1})", "VALUES = tuple([1])", "VALUES = tuple({x for x in ()})",
    "VALUES = tuple([x for x in ()])",
    "from types import MappingProxyType\nVALUES = MappingProxyType({x: x for x in ()})"])
def test_frozenset_constant(repository: tuple[Path, str, Path, Path], source: str) -> None:
    write(repository[0], source)
    assert invoke(repository).returncode == 0


@pytest.mark.parametrize("source", ["VALUES = {1}", "VALUES = set()", "VALUES = []", "VALUES = dict()",
    "VALUES = [x for x in ()]", "VALUES = {x for x in ()}", "VALUES = {x: x for x in ()}",
    "VALUES = tuple([[]])", "from types import MappingProxyType\nVALUES = MappingProxyType({x: [] for x in ()})"])
def test_mutable_constants(repository: tuple[Path, str, Path, Path], source: str) -> None:
    write(repository[0], source)
    assert_failed(invoke(repository), "I4")


@pytest.mark.parametrize(("before", "after", "passes"), [
    ("def f():\n" + "    pass\n" * 41, "def f():\n" + "    ...\n" * 41, True),
    ("def f():\n" + "    pass\n" * 41, "def f():\n" + "    pass\n" * 42, False),
    ("def f(a,b,c,d,e,f): pass", "def f(a,b,c,d,e,f): ...", True),
    ("def f(a,b,c,d,e,f): pass", "def f(a,b,c,d,e,f,g): pass", False),
    ("def f(x):\n" + "    if x: pass\n" * 10, "def f(x):\n" + "    if x: ...\n" * 10, True),
    ("def f(x):\n" + "    if x: pass\n" * 10, "def f(x):\n" + "    if x: pass\n" * 11, False),
    ("def f():\n" + "    pass\n" * 41, "def g():\n" + "    pass\n" * 41, False),
    ("class A:\n def f():\n" + "    pass\n" * 41,
     "class B:\n def f():\n" + "    pass\n" * 41, False),
    ("def f(a,b,c,d,e): pass", "def f(a,b,c,d,e,f): pass", False),
])
def test_frozen_function_debt(before: str, after: str, passes: bool) -> None:
    assert (checker.function_checks(ast.parse(after), ast.parse(before), frozen=True) == []) is passes
    assert checker.function_checks(ast.parse(after), ast.parse(before))


@pytest.mark.parametrize("frozen", [False, True])
def test_shifted_property_setter(frozen: bool) -> None:
    source = ("class Driver:\n @property\n def state(self):\n" + "    pass\n" * 41
              + " @state.setter\n def state(self, value):\n    pass\n")
    shifted = "def helper():\n    pass\n\n" + source
    assert checker.function_checks(ast.parse(shifted), ast.parse(source), frozen) == []
    changed = shifted.replace("def state(self, value):", "def state(self, a, b, c, d, e, f):")
    assert any("arguments" in error for error in checker.function_checks(ast.parse(changed), ast.parse(source), frozen))
