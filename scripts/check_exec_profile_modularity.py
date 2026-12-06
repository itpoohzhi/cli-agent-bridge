"""Проверка изолированного пакета execution-профилей по AST и Git diff."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import subprocess
from dataclasses import dataclass
from graphlib import TopologicalSorter
from pathlib import Path
from typing import cast
def mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in cast(dict[object, object], value)):
        raise ValueError("manifest: expected object")
    return cast(dict[str, object], value)
def sequence(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError("manifest: expected list")
    return cast(list[object], value)
def strings(value: object) -> list[str]:
    result = sequence(value)
    if not all(isinstance(item, str) and item for item in result):
        raise ValueError("manifest: expected nonempty strings")
    return cast(list[str], result)
def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout
def safe_path(value: str) -> str:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != value:
        raise ValueError(f"manifest: unsafe path {value}")
    return value
def declaration(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return bool(cast(object, value)) and all(declaration(v) for v in mapping(cast(object, value)).values())
    return isinstance(value, list) and bool(cast(object, value)) and all(declaration(v) for v in sequence(cast(object, value)))
def baseline_paths(baseline: Path) -> set[str]:
    files = sequence(mapping(cast(object, json.loads(baseline.read_bytes())))["files"])
    paths = [safe_path(str(mapping(item)["path"])) for item in files]
    if not paths or len(paths) != len(set(paths)):
        raise ValueError("baseline: empty/duplicate files")
    return set(paths)
def valid_budget(value: object, frozen: bool) -> bool:
    if isinstance(value, str):
        return frozen and value == "delta<=0,facade<=5"
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 300
def plan(packet: dict[str, object], baseline: Path) -> set[str]:
    modularity = mapping(packet["modularity"])
    reference = mapping(modularity["baseline_ref"])
    if hashlib.sha256(baseline.read_bytes()).hexdigest() != reference["sha256"]:
        raise ValueError("baseline: SHA-256 mismatch")
    frozen = baseline_paths(baseline)
    for key, value in (("state_owners", modularity.get("state_owners")),
                       ("boundaries", packet.get("boundaries") or modularity.get("boundaries"))):
        if not isinstance(value, (dict, list)) or not declaration(cast(object, value)):
            raise ValueError(f"manifest: invalid {key}")
    targets: set[str] = set()
    graph: dict[str, set[str]] = {}
    for raw in sequence(packet["wave_plan"]):
        card = mapping(raw)
        name = str(card.get("id", card.get("card_id", "")))
        paths = strings(card["target_files"])
        if not name or name in graph or not 1 <= len(paths) <= 2:
            raise ValueError("manifest: invalid card")
        budgets = mapping(card["file_line_budget"])
        for path in paths:
            _ = safe_path(path)
            if path in targets or path not in budgets:
                raise ValueError(f"manifest: duplicate/unbudgeted {path}")
            budget = budgets[path]
            if not valid_budget(budget, path in frozen):
                raise ValueError(f"manifest: invalid budget {path}")
            targets.add(path)
        graph[name] = set(strings(card["depends_on"]))
    if not graph or any(deps - graph.keys() for deps in graph.values()):
        raise ValueError("manifest: missing dependency")
    _ = tuple(TopologicalSorter(graph).static_order())
    return targets
def ignored(path: str) -> bool:
    return bool(set(Path(path).parts) & {".ai-team", "__pycache__", ".pytest_cache"})

def changes(root: Path, base: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for row in git(root, "diff", "--numstat", "-z", base).split("\0"):
        if not row:
            continue
        added, deleted, path = row.split("\t", 2)
        _ = safe_path(path)
        result[path] = int(added) - int(deleted)
    for path in git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
        if path:
            result[safe_path(path)] = 0
    return {path: delta for path, delta in result.items() if not ignored(path)}

def complexity(node: ast.AST) -> int:
    """McCabe считает ветвления управления, отдельно от булевых выражений."""
    score = 1
    for child in ast.walk(node):
        if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler)):
            score += 1
        elif isinstance(child, (ast.Try, ast.TryStar)) and child.orelse:
            score += 1
        elif isinstance(child, ast.Match):
            score += len(child.cases)
    return score

def function_metrics(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, int, int]:
    start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    args = node.args
    parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    count = sum(arg.arg not in {"self", "cls"} for arg in parameters)
    count += int(args.vararg is not None) + int(args.kwarg is not None)
    return (node.end_lineno or node.lineno) - start + 1, count, complexity(node)

FunctionKey = tuple[str, tuple[str, ...]]
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

def function_index(tree: ast.AST, prefix: str = "") -> dict[FunctionKey, FunctionNode]:
    result: dict[FunctionKey, FunctionNode] = {}
    for node in ast.iter_child_nodes(tree):
        name = prefix
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = f"{prefix}.{node.name}" if prefix else node.name
        nested = function_index(node, name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            nested[(name, tuple(ast.dump(d) for d in node.decorator_list))] = node
        if result.keys() & nested.keys():
            raise ValueError("AST: ambiguous qualified function")
        result.update(nested)
    return result

def function_checks(tree: ast.Module, old: ast.Module, frozen: bool = False) -> list[str]:
    previous = function_index(old)
    errors: list[str] = []
    for key, node in function_index(tree).items():
        original_node = previous.get(key)
        if original_node is not None and ast.dump(node) == ast.dump(original_node):
            continue
        metrics = function_metrics(node)
        baseline = function_metrics(original_node) if frozen and original_node is not None else (0, 0, 0)
        legacy = any(value > cap for value, cap in zip(baseline, (40, 5, 10)))
        for value, original, cap, label in zip(metrics, baseline, (40, 5, 10),
                                              ("function lines >40", "arguments >5", "C901 >10")):
            if (legacy and value > original) or (not legacy and value > cap):
                errors.append(f"I1: {key[0]}: {label}")
    return errors

def imports(tree: ast.Module, module: str) -> set[str]:
    result: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = "core." if node.level else ""
            source = prefix + (node.module or "")
            result.add(source)
            result.update(f"{source.rstrip('.')}.{alias.name}" for alias in node.names)
    if any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
           and n.func.id == "__import__" for n in ast.walk(tree)):
        raise ValueError(f"imports: dynamic import in {module}")
    return result

def state_checks(tree: ast.Module) -> list[str]:
    errors: list[str] = []
    forbidden = {"dict", "list", "set", "Lock", "RLock", "Event", "defaultdict", "deque"}
    protected = {id(arg) for call in ast.walk(tree) if isinstance(call, ast.Call)
                 for arg in call.args if
                 (getattr(call.func, "id", "") == "MappingProxyType" and isinstance(arg, (ast.Dict, ast.DictComp)))
                 or (getattr(call.func, "id", "") in {"frozenset", "tuple"}
                     and isinstance(arg, (ast.Set, ast.SetComp, ast.List, ast.ListComp)))}
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for node in ast.walk(statement):
            if isinstance(node, (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)):
                if id(node) not in protected:
                    errors.append("I4: mutable module collection")
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name in forbidden:
                    errors.append("I4: mutable module factory")
    return errors

def layers(root: Path) -> list[str]:
    graph: dict[str, set[str]] = {}
    errors: list[str] = []
    paths = set((root / "core").glob("exec_profile_*.py"))
    paths.add(root / "core/zc_tools_request_policy.py")
    banned = {"os", "pathlib", "subprocess", "http", "socket", "urllib", "adapters",
              "server", "json", "shutil", "tempfile"}
    for path in sorted(paths):
        if not path.exists():
            continue
        module = f"core.{path.stem}"
        dependencies = imports(ast.parse(path.read_text()), module)
        if path.stem in {"exec_profile_policy", "zc_tools_request_policy"}:
            if any(set(name.split(".")) & banned for name in dependencies):
                errors.append(f"I3: forbidden domain import: {path.name}")
        graph[module] = dependencies
    edges = {name: deps & graph.keys() for name, deps in graph.items()}
    _ = tuple(TopologicalSorter(edges).static_order())
    return errors

def code(root: Path, base: str, targets: set[str], baseline: Path) -> list[str]:
    frozen = baseline_paths(baseline)
    errors = layers(root)
    for path, delta in changes(root, base).items():
        if path not in targets:
            errors.append(f"I5: path outside wave_plan: {path}")
        if not path.endswith(".py"):
            continue
        source = (root / path).read_text()
        tree = ast.parse(source, filename=path)
        old_result = subprocess.run(["git", "-C", str(root), "show", f"{base}:{path}"],
                                    capture_output=True, text=True)
        if old_result.returncode and path in git(root, "ls-tree", "-r", "--name-only", base).splitlines():
            raise ValueError(f"git: cannot read base file {path}")
        old = ast.parse(old_result.stdout if not old_result.returncode else "")
        if path in frozen and delta > 0:
            errors.append(f"I2: monolith grew: {path}")
        if path not in frozen and len(source.splitlines()) > 300:
            errors.append(f"I1: file lines >300: {path}")
        errors.extend(f"{path}: {error}" for error in function_checks(tree, old, path in frozen))
        if old_result.returncode and Path(path).match("core/exec_profile_*.py"):
            errors.extend(f"{path}: {error}" for error in state_checks(tree))
    return errors
@dataclass
class Options:
    phase: str = ""
    base: str | None = None
    packet: Path = Path(".")
    baseline: Path = Path(".")
    repo_root: Path = Path(".")

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--phase", required=True, choices=("plan", "code"))
    _ = parser.add_argument("--base")
    _ = parser.add_argument("--packet", required=True, type=Path)
    _ = parser.add_argument("--baseline", required=True, type=Path)
    _ = parser.add_argument("--repo-root", type=Path, default=Path("."))
    args = parser.parse_args(namespace=Options())
    errors: list[str] = []
    try:
        targets = plan(mapping(cast(object, json.loads(args.packet.read_bytes()))), args.baseline)
        if args.phase == "code":
            if not args.base:
                raise ValueError("code: --base required")
            errors = code(args.repo_root, args.base, targets, args.baseline)
    except (OSError, ValueError, KeyError, TypeError, SyntaxError, subprocess.SubprocessError) as exc:
        errors.append(str(exc))
    print(json.dumps({"status": "FAIL" if errors else "PASS", "phase": args.phase,
                      "violations": errors}, ensure_ascii=False))
    return int(bool(errors))
if __name__ == "__main__":
    raise SystemExit(main())
