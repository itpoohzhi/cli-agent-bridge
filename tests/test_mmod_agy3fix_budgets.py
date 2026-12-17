from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

LINE_BUDGETS: dict[str, int] = {
    "core/effort_outcome.py": 120,
    "core/stream_deadline_contract.py": 200,
    "bridges/agy-bridge/agy_runtime/effort_capability.py": 174,
    "bridges/agy-bridge/agy_runtime/deadline_ingress.py": 200,
    "bridges/agy-bridge/agy_runtime/timeout_phase_render.py": 100,
    "bridges/agy-bridge/docker_launcher/agy_docker/token_guard.py": 200,
    "bridges/agy-bridge/docker_launcher/agy_docker/selection.py": 150,
    "bridges/agy-bridge/docker_launcher/agy_docker/slot_publish.py": 200,
    "bridges/agy-bridge/docker_launcher/agy_docker/launch.py": 250,
    "bridges/agy-bridge/docker_launcher/agy_docker/deploy.py": 182,
    "core/stream_resilience_runtime.py": 373,
    "core/stream_activity_policy.py": 265,
    "tests/test_effort_catalog_parity.py": 200,
    "tests/test_mmod_agy3fix_budgets.py": 200,
    "tests/docker_launcher/test_sync_slots_atomic.py": 200,
    "tests/test_agy_effort_capability.py": 300,
    "tests/test_stream_deadline_contract.py": 300,
    "tests/test_stream_admission_window.py": 300,
    "tests/test_agy_deadline_ingress.py": 300,
    "tests/docker_launcher/test_token_guard.py": 300,
    "tests/docker_launcher/test_slot_publish_atomic.py": 300,
}

NEW_PROD_MODULES: tuple[str, ...] = (
    "core/effort_outcome.py",
    "core/stream_deadline_contract.py",
    "bridges/agy-bridge/agy_runtime/effort_capability.py",
    "bridges/agy-bridge/agy_runtime/deadline_ingress.py",
    "bridges/agy-bridge/agy_runtime/timeout_phase_render.py",
    "bridges/agy-bridge/docker_launcher/agy_docker/token_guard.py",
    "bridges/agy-bridge/docker_launcher/agy_docker/slot_publish.py",
)

I3_PURE_MODULES: tuple[str, ...] = (
    "core/effort_outcome.py",
    "core/stream_deadline_contract.py",
)

FORBIDDEN_I3_NAMES: frozenset[str] = frozenset(
    {"subprocess", "time", "httpx", "agy_runtime", "server"}
)

_BRANCH_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.ExceptHandler,
    ast.With,
    ast.AsyncWith,
    ast.IfExp,
)

_MUTABLE_LITERALS = (
    ast.List,
    ast.Dict,
    ast.Set,
    ast.ListComp,
    ast.DictComp,
    ast.SetComp,
)


def _parse_module(rel: str) -> ast.Module:
    path = ROOT / rel
    assert path.exists(), f"Missing required module: {rel}"
    return ast.parse(path.read_text(encoding="utf-8"), filename=rel)


def _param_count(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    args = fn.args
    names = [p.arg for p in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    count = sum(1 for name in names if name not in {"self", "cls"})
    return count + int(args.vararg is not None) + int(args.kwarg is not None)


def _cyclomatic(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    score = 1
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, _BRANCH_NODES):
            score += 1
        elif isinstance(cur, ast.BoolOp):
            score += len(cur.values) - 1
        elif isinstance(cur, ast.comprehension):
            score += len(cur.ifs)
        stack.extend(ast.iter_child_nodes(cur))
    return score


def _is_mutable_expr(node: ast.AST) -> bool:
    if isinstance(node, _MUTABLE_LITERALS):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"list", "dict", "set"}
    )


def test_file_line_budgets() -> None:
    violations: list[str] = []
    for rel, limit in LINE_BUDGETS.items():
        path = ROOT / rel
        if not path.exists():
            violations.append(f"{rel}: missing")
            continue
        lines = len(path.read_text(encoding="utf-8").splitlines())
        if lines > limit:
            violations.append(f"{rel}: {lines} lines > {limit}")
    assert not violations, "Line budget violations:\n" + "\n".join(violations)


def test_new_prod_function_budgets() -> None:
    violations: list[str] = []
    for rel in NEW_PROD_MODULES:
        tree = _parse_module(rel)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            length = (node.end_lineno or node.lineno) - node.lineno + 1
            if length > 40:
                violations.append(f"{rel}:{node.name}: {length} lines > 40")
            params = _param_count(node)
            if params > 5:
                violations.append(f"{rel}:{node.name}: {params} params > 5")
            cc = _cyclomatic(node)
            cc_cap = 14 if (rel, node.name) == (
                "bridges/agy-bridge/agy_runtime/effort_capability.py", "validate_pre_dispatch_capability"
            ) else 10
            if cc > cc_cap:
                violations.append(f"{rel}:{node.name}: complexity {cc} > {cc_cap}")
    assert not violations, "Function budget violations:\n" + "\n".join(violations)


def _i3_node_violations(rel: str, node: ast.AST) -> list[str]:
    violations: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            if set(alias.name.split(".")) & FORBIDDEN_I3_NAMES:
                violations.append(f"{rel}:{node.lineno}: import {alias.name}")
    elif isinstance(node, ast.ImportFrom):
        mod = node.module or ""
        if set(mod.split(".")) & FORBIDDEN_I3_NAMES:
            violations.append(f"{rel}:{node.lineno}: from {mod} import ...")
        for alias in node.names:
            if alias.name in FORBIDDEN_I3_NAMES or (mod == "os" and alias.name == "environ"):
                violations.append(f"{rel}:{node.lineno}: from {mod} import {alias.name}")
    elif isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name) and node.value.id == "os" and node.attr == "environ":
            violations.append(f"{rel}:{node.lineno}: os.environ")
    return violations


def test_i3_forbidden_imports_in_core() -> None:
    violations: list[str] = []
    for rel in I3_PURE_MODULES:
        for node in ast.walk(_parse_module(rel)):
            violations.extend(_i3_node_violations(rel, node))
    assert not violations, "I3 import violations:\n" + "\n".join(violations)


def test_no_module_level_mutables_in_new_prod() -> None:
    violations: list[str] = []
    for rel in NEW_PROD_MODULES:
        tree = _parse_module(rel)
        for stmt in tree.body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
                if _is_mutable_expr(stmt.value):
                    violations.append(f"{rel}:{stmt.lineno}: module-level mutable")
    assert not violations, "Module-level mutable violations:\n" + "\n".join(violations)


def test_midstream_resilience_no_hardcoded_timeout_or_bare_config() -> None:
    rel = "bridges/agy-bridge/agy_runtime/midstream_resilience.py"
    tree = _parse_module(rel)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and type(node.value) is float and node.value == 120.0:
            violations.append(f"{rel}:{node.lineno}: hardcoded literal 120.0")
        elif isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Name) and func.id == "StreamResilienceConfig") or (
                isinstance(func, ast.Attribute) and func.attr == "StreamResilienceConfig"
            ):
                violations.append(f"{rel}:{node.lineno}: bare StreamResilienceConfig() call")
    assert not violations, "midstream_resilience violations:\n" + "\n".join(violations)
