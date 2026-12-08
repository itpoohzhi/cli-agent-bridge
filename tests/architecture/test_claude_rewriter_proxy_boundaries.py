"""Frozen-base AST ratchets for the rewriter policy, facade and state owner."""
from __future__ import annotations

import ast
import hashlib
import subprocess
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = "6c821170e8669ca1eaf232db440717a04d62908a"
PROXY = "core/stdio_resident/claude_rewriter_proxy.py"
FACADE = "core/stdio_resident/claude_thinking_rewriter.py"
WIRE = "core/stdio_resident/runtime_wire.py"
HOOK = "core/hub_shutdown_hooks.py"
MAIN = "tests/test_claude_rewriter_uz_proxy.py"
SELF = "tests/architecture/test_claude_rewriter_proxy_boundaries.py"
LEGACY = "tests/test_claude_p_cache_and_thinking_fix.py"
TOUCHED = (PROXY, FACADE, WIRE, HOOK)
NEW = (PROXY, MAIN, SELF)
Function = ast.FunctionDef | ast.AsyncFunctionDef


def _git(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(("git", "-C", str(ROOT), *args), capture_output=True, check=False)


def _has_base() -> bool:
    if _git("cat-file", "-e", f"{BASE}^{{commit}}").returncode == 0:
        return True
    assert _git("rev-parse", "--is-shallow-repository").stdout.strip() == b"true", "missing frozen base"
    return False


def _baseline(path: str) -> str:
    result = _git("show", f"{BASE}:{path}")
    assert result.returncode == 0, f"missing baseline blob: {path}"
    return result.stdout.decode("utf-8")


def _source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _tree(path: str) -> ast.Module:
    return ast.parse(_source(path), filename=path)


def _functions(node: ast.AST, prefix: str = "") -> dict[str, Function]:
    result: dict[str, Function] = {}
    for child in ast.iter_child_nodes(node):
        name = prefix
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = prefix + child.name + "."
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert name not in result, f"ambiguous definition: {name}"
            result[name] = child
        nested = _functions(child, name)
        assert not result.keys() & nested.keys(), "ambiguous qualified definitions"
        result.update(nested)
    return result


def _start(fn: Function) -> int:
    return min(n.lineno for n in (fn, *fn.decorator_list))


def _own_nodes(fn: Function) -> list[ast.AST]:
    result: list[ast.AST] = []
    pending: list[ast.AST] = list(fn.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        result.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return result


def _complexity(fn: Function) -> int:
    branches = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler)
    total = 1
    for node in _own_nodes(fn):
        total += int(isinstance(node, branches))
        if isinstance(node, (ast.Try, ast.TryStar)) and node.orelse:
            total += 1
        if isinstance(node, ast.Match):
            total += sum(not isinstance(c.pattern, ast.MatchAs) or c.pattern.pattern is not None or c.guard is not None for c in node.cases)
    return total


def _check_function(fn: Function, path: str) -> None:
    args = fn.args
    names = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    count = sum(n not in ("self", "cls") for n in names) + int(args.vararg is not None) + int(args.kwarg is not None)
    metrics = (("LOC", (fn.end_lineno or fn.lineno) - _start(fn) + 1, 40), ("args", count, 5), ("CC", _complexity(fn), 10))
    for label, value, limit in metrics:
        assert value <= limit, f"{path}:{fn.lineno} {fn.name}: {label}={value}>{limit}"


def test_modularity_limits() -> None:
    budgets = ((PROXY, 300), (FACADE, 381), (WIRE, 300), (HOOK, 140), (MAIN, 300), (SELF, 250))
    has_base = _has_base()
    for path, limit in budgets:
        source = _source(path)
        assert len(source.splitlines()) <= limit, path
        old = _baseline(path) if path not in NEW and has_base else ""
        old_functions = _functions(ast.parse(old))
        for name, fn in _functions(ast.parse(source)).items():
            previous = old_functions.get(name)
            if previous is not None and ast.dump(previous) == ast.dump(fn):
                before = old.splitlines()[_start(previous) - 1:previous.end_lineno]
                after = source.splitlines()[_start(fn) - 1:fn.end_lineno]
                if before == after:
                    continue
            _check_function(fn, path)


def test_baseline_facades() -> None:
    source = _source(FACADE)
    assert len(source.splitlines()) <= 381
    assert not any(name in source for name in ("_SINGLETON", "_resolve_proxy_url", "proxy_merged"))
    assert any("claude_rewriter_proxy" in name for name in _imports(_tree(FACADE), FACADE))
    if not _has_base():
        return
    frozen = ((FACADE, 381, "08269f65af2ff9cc3078514d158ac4065e0c4d295646362d3ad406550039befc"),
              (LEGACY, 419, "3766b081c90528cbc41cfdf5879ef636a3c83bf675c76a3275dbd093d6453028"))
    for path, loc, digest in frozen:
        baseline = _baseline(path)
        assert len(baseline.splitlines()) == loc
        assert hashlib.sha256(baseline.encode()).hexdigest() == digest
    assert (ROOT / LEGACY).read_bytes() == _baseline(LEGACY).encode()
    for path in ("core/stdio_resident/claude_standby_adapter.py", "core/exec_profile_claude_wire.py", "bridges/claude-p-bridge/server.py"):
        assert (ROOT / path).read_bytes() == _baseline(path).encode(), path
    diff = _git("diff", "--numstat", BASE, "--", FACADE)
    assert diff.returncode == 0
    for line in diff.stdout.decode().splitlines():
        added, removed, path = line.split("\t")
        assert path == FACADE and int(added) - int(removed) <= 0, line


def _imports(tree: ast.Module, path: str) -> set[str]:
    names: set[str] = set()
    package = path.removesuffix(".py").replace("/", ".").rsplit(".", 1)[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module or ""
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def _io_aliases(tree: ast.Module, banned: set[str]) -> set[str]:
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                origin = (node.module or "") if isinstance(node, ast.ImportFrom) else alias.name
                if origin.split(".")[0] in banned or alias.name in banned:
                    aliases.add(alias.asname or alias.name.split(".")[0])
    return aliases


def _pure_functions(tree: ast.Module) -> None:
    functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    pending = ["parse_models", "resolve_target", "mask_proxy_url"]
    assert all(name in functions for name in pending)
    checked: set[str] = set()
    banned = {"os", "Path", "open", "io", "socket", "ssl", "http", "subprocess", "requests", "pathlib", "urllib.request", "read_regular_file_nofollow", "environ", "getenv"}
    banned.update(_io_aliases(tree, banned))
    while pending:
        name = pending.pop()
        if name in checked:
            continue
        checked.add(name)
        for node in ast.walk(functions[name]):
            if isinstance(node, ast.Name):
                assert node.id not in banned, f"impure parser {name}: {node.id}"
            if isinstance(node, ast.Attribute):
                assert node.attr not in banned, f"impure parser {name}: {node.attr}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions:
                pending.append(node.func.id)


def test_dependency_boundaries() -> None:
    modules = {p.removesuffix(".py").replace("/", "."): p for p in TOUCHED}
    graph: dict[str, set[str]] = {}
    for module, path in modules.items():
        imports = _imports(_tree(path), path)
        assert not any(n == "bridges" or n.startswith("bridges.") for n in imports), path
        graph[module] = {m for m in modules if any(n == m or n.startswith(m + ".") for n in imports)}
    assert not any(n.endswith("claude_thinking_rewriter") for n in graph[PROXY.removesuffix(".py").replace("/", ".")])
    assert tuple(TopologicalSorter(graph).static_order())
    _pure_functions(_tree(PROXY))
    for path in (PROXY, FACADE):
        assert not any(isinstance(n, ast.Constant) and any(p in str(n.value) for p in ("10809", "10820")) for n in ast.walk(_tree(path))), path


def _module_nodes(tree: ast.Module) -> list[ast.AST]:
    result: list[ast.AST] = []
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(node, ast.AnnAssign):
            pending.extend([node.value] if node.value is not None else [])
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset":
            continue  # Mutable literal used only to construct an immutable constant.
        if isinstance(node, ast.Subscript):  # Runtime type aliases, e.g. Callable[[Key], Server].
            continue
        result.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return result


def test_state_owner() -> None:
    for path in (PROXY, FACADE):
        for node in _module_nodes(_tree(path)):
            assert not isinstance(node, (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)), path
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in ("dict", "list", "set"), path
    tree = _tree(PROXY)
    owners = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ClaudeRewriterRegistry"]
    assert len(owners) == 1
    refs = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "_instances"]
    assert refs and all(isinstance(n.value, ast.Name) and n.value.id == "self" for n in refs)
    assert {id(n) for n in refs} <= {id(n) for n in ast.walk(owners[0])}
    assert any(isinstance(n.ctx, ast.Store) for n in refs)
    snapshots = [n for n in owners[0].body if isinstance(n, ast.FunctionDef) and n.name == "snapshot_keys"]
    assert len(snapshots) == 1
    returns = [n.value for n in ast.walk(snapshots[0]) if isinstance(n, ast.Return)]
    assert returns and all(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "tuple" for n in returns)
    assert not any(isinstance(n, ast.Return) and isinstance(n.value, ast.Attribute) and n.value.attr == "_instances" for n in ast.walk(tree))
    for path in (FACADE, WIRE, HOOK):
        assert not any(isinstance(n, ast.Attribute) and n.attr == "_instances" for n in ast.walk(_tree(path))), path
