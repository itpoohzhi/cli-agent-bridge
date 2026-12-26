from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NEW_MODULES = (
    "core/agy_resume_policy.py",
    "core/agy_conversation_store.py",
    "core/agy_resume_plan.py",
    "adapters/agy_resume_guard.py",
    "adapters/agy_image_names.py",
    "adapters/agy_turn_resume.py",
    "adapters/agy_resume_config_io.py",
    "core/agy_resume_json.py",
    "core/agy_resume_json_atoms.py",
    "core/agy_resume_json_depth.py",
    "core/agy_resume_json_snapshot.py",
    "adapters/agy_resume_lifecycle.py",
)
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _line_count(rel: str) -> int:
    return len(_read(rel).splitlines())


def _parse(rel: str) -> ast.Module:
    return ast.parse(_read(rel), filename=rel)


def _has_future_annotations(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            return any(alias.name == "annotations" for alias in node.names)
    return False


def _iter_functions(tree: ast.AST) -> list[FunctionNode]:
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _start_line(fn: FunctionNode) -> int:
    return min([d.lineno for d in fn.decorator_list] + [fn.lineno])


def _param_count(fn: FunctionNode) -> int:
    args = fn.args
    names = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    count = sum(1 for name in names if name not in {"self", "cls"})
    return count + int(args.vararg is not None) + int(args.kwarg is not None)


def _complexity(fn: ast.AST) -> int:
    score = 1
    for node in ast.walk(fn):
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.IfExp, ast.comprehension)):
            score += 1
        elif isinstance(node, ast.BoolOp):
            score += len(node.values) - 1
        elif isinstance(node, ast.Match):
            score += len(node.cases)
    return score


def _is_mutable_expr(node: ast.expr) -> bool:
    if isinstance(node, (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)):
        return True
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in {"dict", "list", "set", "OrderedDict", "defaultdict"}
    if isinstance(func, ast.Attribute):
        return func.attr in {"dict", "list", "set", "OrderedDict", "defaultdict"}
    return False


def _imported_modules(tree: ast.AST) -> set[str]:
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if base:
                mods.add(base)
            mods.update(f"{base}.{alias.name}" if base else alias.name for alias in node.names)
    return mods


def _violates(mods: set[str], prefixes: tuple[str, ...]) -> set[str]:
    return {m for m in mods if any(m == p or m.startswith(f"{p}.") for p in prefixes)}


_FORBIDDEN_IO = frozenset(
    (
        "os sys socket ssl subprocess asyncio httpx aiohttp websockets requests urllib curl_cffi "
        "litestar sqlalchemy asyncpg psycopg sqlite3 redis valkey stat pathlib io hashlib fcntl "
        "shutil tempfile time logging pickle ctypes importlib selectors select signal threading"
    ).split()
)


def test_resume_policy_is_pure_no_io_imports() -> None:
    for module in ("core/agy_resume_policy.py", "core/agy_resume_json.py", "core/agy_resume_json_atoms.py", "core/agy_resume_json_depth.py", "core/agy_resume_json_snapshot.py"):
        imported = _imported_modules(_parse(module))
        bad = sorted({name for name in imported if name.split(".")[0] in _FORBIDDEN_IO})
        assert not bad, (module, bad)


def test_line_limits() -> None:
    limits = {"core/agy_resume_policy.py": 80, "core/agy_conversation_store.py": 160, "core/agy_resume_plan.py": 160, "adapters/agy_resume_guard.py": 160, "adapters/agy_image_names.py": 60, "adapters/agy_resume_config_io.py": 80, "core/agy_resume_json.py": 120, "core/agy_resume_json_atoms.py": 120, "core/agy_resume_json_depth.py": 120, "core/agy_resume_json_snapshot.py": 135, "adapters/agy_resume_lifecycle.py": 70, "adapters/agy_turn_resume.py": 250, "adapters/agy_runtime.py": 478, "adapters/agy_adapter.py": 225}
    over = {path: (n, limit) for path, limit in limits.items() if (n := _line_count(path)) > limit}
    assert not over, over


def test_new_modules_have_future_annotations() -> None:
    for rel in NEW_MODULES:
        assert _has_future_annotations(_parse(rel)), rel


def test_function_limits() -> None:
    for rel in NEW_MODULES:
        for fn in _iter_functions(_parse(rel)):
            start = _start_line(fn)
            end = fn.end_lineno or fn.lineno
            assert end - start + 1 <= 40, (rel, fn.name)
            assert _param_count(fn) <= 5, (rel, fn.name)
            assert _complexity(fn) <= 10, (rel, fn.name)


def test_no_mutable_module_state() -> None:
    for rel in NEW_MODULES:
        for stmt in _parse(rel).body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                value = stmt.value
                assert value is None or not _is_mutable_expr(value), (rel, stmt.lineno)


def test_import_boundaries() -> None:
    rules = {"core/agy_resume_policy.py": ("adapters", "bridges"), "core/agy_conversation_store.py": ("adapters", "bridges"), "core/agy_resume_plan.py": ("adapters", "bridges"), "adapters/agy_resume_guard.py": ("bridges", "adapters.agy_runtime"), "adapters/agy_image_names.py": ("bridges", "adapters.agy_runtime"), "adapters/agy_resume_config_io.py": ("bridges", "adapters.agy_runtime"), "core/agy_resume_json.py": ("adapters", "bridges"), "core/agy_resume_json_atoms.py": ("adapters", "bridges"), "core/agy_resume_json_depth.py": ("adapters", "bridges"), "core/agy_resume_json_snapshot.py": ("adapters", "bridges"), "adapters/agy_resume_lifecycle.py": ("bridges", "adapters.agy_runtime"), "adapters/agy_turn_resume.py": ("bridges", "adapters.agy_runtime"), "adapters/agy_runtime.py": ("bridges", "core.agy_conversation_store"), "adapters/agy_adapter.py": ("bridges", "core.agy_conversation_store")}
    for rel, prefixes in rules.items():
        bad = _violates(_imported_modules(_parse(rel)), prefixes)
        assert not bad, (rel, bad)


def test_records_attribute_only_in_store() -> None:
    files = (*NEW_MODULES, "adapters/agy_runtime.py", "adapters/agy_adapter.py")
    for rel in files:
        if rel == "core/agy_conversation_store.py":
            continue
        bad = [n.lineno for n in ast.walk(_parse(rel)) if isinstance(n, ast.Attribute) and n.attr == "_records"]
        assert not bad, (rel, bad)


def test_runtime_has_no_local_safe_image_regex() -> None:
    tree = _parse("adapters/agy_runtime.py")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                assert not (isinstance(target, ast.Name) and target.id == "_SAFE_IMAGE_NAME_RE"), node.lineno
