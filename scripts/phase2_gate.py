#!/usr/bin/env python3
"""Офлайн-гейт контрактов и архитектуры Фазы 2."""
from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypedDict, cast

ROOT = Path(__file__).resolve().parents[1]
BASE = "76723e651261fcad61ef0c993feb63b50c254868"
NEW = (
    "core/adapter_hooks.py", "core/engine_profile.py", "core/response_header_policy.py",
    "core/engine_runtime.py", "adapters/agy_state.py", "adapters/agy_config.py",
    "adapters/agy_runtime.py", "adapters/agy_adapter.py", "tests/test_phase2_contract.py",
    "scripts/phase2_gate.py",
)
TYPED = (*NEW, "core/hub_shutdown_hooks.py", "core/observability_policy.py",
         "core/observability_endpoint.py", "core/lifecycle.py")
LINT = (*TYPED, "core/backend_adapter.py", "core/stdio_resident/resident_runtime.py",
        "server.py", "bridges/agy-bridge/server.py")
SUITES = ("structure", "crosswalk", "imports", "anti-wrapper", "phase1-launch",
          "lint-types-compile", "contract-pytest")
PHASE2_MODULES = {"core.adapter_hooks", "core.engine_profile", "core.response_header_policy",
                 "core.engine_runtime", "core.hub_shutdown_hooks", "core.observability_policy",
                 "core.observability_endpoint", "adapters.agy_state", "adapters.agy_config",
                 "adapters.agy_runtime", "adapters.agy_adapter"}


class Check(TypedDict):
    name: str
    status: str
    details: object


def command(argv: list[str], clean_ci: bool = False) -> subprocess.CompletedProcess[str]:
    """Выполняет команду из корня без вывода вне JSON-отчёта."""
    env = dict(os.environ)
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    if clean_ci:
        _ = env.pop("GITHUB_ACTIONS", None)
    return subprocess.run(argv, cwd=ROOT, env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", check=False)


def git(*args: str) -> str:
    result = command(["git", *args])
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def baseline_paths(base: str) -> list[str]:
    paths = git("ls-tree", "-r", "--name-only", base, "--", "*.py").splitlines()
    # Некоторые версии ls-tree трактуют wildcard как буквальный путь.
    if not paths:
        paths = git("ls-tree", "-r", "--name-only", base).splitlines()
    paths = [name for name in paths if name.endswith(".py")]
    require(bool(paths), "В baseline не найдены Python-файлы")
    return paths


def structure(base: str) -> object:
    grown: dict[str, int] = {}
    count = 0
    total_delta = 0
    for name in baseline_paths(base):
        baseline = len(git("show", f"{base}:{name}").splitlines())
        if baseline <= 300:
            continue
        count += 1
        path = ROOT / name
        if path.is_file():
            delta = len(path.read_bytes().splitlines()) - baseline
            total_delta += delta
            if delta > 0:
                grown[name] = delta
    require(not grown, f"Выросшие монолиты: {grown}")
    for name in NEW:
        require(len((ROOT / name).read_bytes().splitlines()) <= 300, f"Лимит LOC: {name}")
    return {"baseline_monoliths": count, "grown_monoliths": 0, "legacy_delta_loc": total_delta}


def manifest() -> dict[str, object]:
    return cast(dict[str, object], json.loads(
        (ROOT / "architecture/phase2_manifest.json").read_text(encoding="utf-8")))


def mapping(value: object) -> dict[str, object]:
    require(isinstance(value, dict), "Ожидается JSON-объект")
    return cast(dict[str, object], value)


def forbidden() -> set[str]:
    tree = ast.parse((ROOT / "adapters/agy_state.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "FORBIDDEN_LEGACY_AGY_MODULES":
                require(isinstance(node.value, ast.Tuple), "Ожидается кортеж legacy-модулей")
                value = cast(ast.Tuple, node.value)
                return {str(part.value) for part in value.elts if isinstance(part, ast.Constant)}
    raise ValueError("Не найден FORBIDDEN_LEGACY_AGY_MODULES")


def crosswalk() -> object:
    data = manifest()
    require(data.get("schema_version") == "phase2-manifest/1", "Версия манифеста")
    require(len(mapping(data.get("state_owner_positions"))) == 47, "Число позиций состояния")
    legacy = data.get("forbidden_legacy_agy_modules")
    require(isinstance(legacy, list), "Ожидается список legacy-модулей")
    require(set(cast(list[str], legacy)) == forbidden() and len(forbidden()) == 14,
            "Список 14 legacy-модулей")
    catalog = mapping(data.get("agy_config_catalog"))
    classes = {"startup", "reloadable", "secret", "non_env", "compat_alias"}
    require(sum(key.startswith("AGY_") and value in classes
                for key, value in catalog.items() if isinstance(value, str)) >= 300,
            "Недостаточно классифицированных AGY-идентификаторов")
    walk = mapping(data.get("m_mod_crosswalk"))
    require(all(f"M-MOD-I{i}" in walk for i in range(1, 6)), "Неполный M-MOD crosswalk")
    require(bool(mapping(data.get("golden_agy_wire_snapshot")).get("endpoints")),
            "Пустой golden wire snapshot")
    return "Манифест проверен"


def runtime_nodes(tree: ast.AST) -> Iterator[ast.AST]:
    """Обходит import-time код, пропуская определения и TYPE_CHECKING-ветви."""
    if isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return
    yield tree
    children = (tree.orelse if isinstance(tree, ast.If)
                and ast.unparse(tree.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}
                else ast.iter_child_nodes(tree))
    for child in children:
        yield from runtime_nodes(child)


def import_names(tree: ast.AST, package: str, runtime: bool = False) -> set[str]:
    """Разрешает статические импорты и литеральные import_module в выбранном обходе."""
    names: set[str] = set()
    for node in runtime_nodes(tree) if runtime else ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = package.split(".")
            if node.level:
                prefix = prefix[:len(prefix) - node.level + 1]
            else:
                prefix = []
            module = ".".join([*prefix, *([node.module] if node.module else [])])
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call) and ast.unparse(node.func) in {"importlib.import_module", "import_module"}:
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                names.add(node.args[0].value)
    return names


def components(graph: dict[str, set[str]]) -> list[list[str]]:
    """Находит компоненты сильной связности алгоритмом Тарьяна."""
    indices: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    active: set[str] = set()
    result: list[list[str]] = []
    def visit(node: str) -> None:
        indices[node] = low[node] = len(indices)
        stack.append(node)
        active.add(node)
        for child in sorted(graph[node]):
            if child not in indices:
                visit(child)
                low[node] = min(low[node], low[child])
            elif child in active:
                low[node] = min(low[node], indices[child])
        if low[node] == indices[node]:
            group: list[str] = []
            while True:
                child = stack.pop()
                active.remove(child)
                group.append(child)
                if child == node:
                    break
            result.append(group)
    for node in sorted(graph):
        if node not in indices:
            visit(node)
    return result


def agy_trees() -> list[tuple[str, ast.Module]]:
    return [(str(path.relative_to(ROOT)), ast.parse(path.read_text(encoding="utf-8")))
            for path in sorted((ROOT / "adapters").glob("agy_*.py"))]


def imports() -> object:
    modules: dict[str, tuple[Path, str]] = {}
    for folder in ("core", "adapters"):
        for path in (ROOT / folder).rglob("*.py"):
            parts = list(path.relative_to(ROOT).with_suffix("").parts)
            package = ".".join(parts[:-1])
            name = package if parts[-1] == "__init__" else ".".join(parts)
            modules[name] = (path, package)
    trees = {name: ast.parse(path.read_text(encoding="utf-8")) for name, (path, _) in modules.items()}
    for runtime in (True, False):
        graph = {name: import_names(trees[name], package, runtime) & modules.keys()
                 for name, (_, package) in modules.items()}
        cycles = [group for group in components(graph)
                  if (len(group) > 1 or group[0] in graph[group[0]])
                  and (runtime or PHASE2_MODULES.intersection(group))]
        require(not cycles, f"Циклические SCC ({'runtime' if runtime else 'phase2-full'}): {cycles}")
    banned = forbidden() | {"bridges", "server"}
    for name, tree in agy_trees():
        bad = {item for item in import_names(tree, "adapters") if set(item.split(".")) & banned}
        require(not bad, f"Запрещённые импорты {name}: {sorted(bad)}")
    return {"modules": len(modules), "runtime_cyclic_scc": 0, "phase2_full_cyclic_scc": 0}


def anti_wrapper() -> object:
    banned = {"HTTPServer", "ThreadingHTTPServer", "BaseHTTPRequestHandler", "socketserver"}
    for name, tree in agy_trees():
        names = import_names(tree, "adapters")
        definitions = {node.name for node in ast.walk(tree)
                       if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))}
        aliases = {node.asname for node in ast.walk(tree) if isinstance(node, ast.alias)}
        require(not ((definitions | aliases) & banned), f"HTTP-определения: {name}")
        require(not any(set(item.split(".")) & banned or item == "http.server"
                        or item.startswith("http.server.") for item in names),
                f"HTTP-импорты: {name}")
    return "HTTP-обёртки отсутствуют"


def run_commands(commands: list[list[str]]) -> object:
    results: list[dict[str, object]] = []
    for argv in commands:
        result = command([sys.executable, *argv], "basedpyright" in argv or "tools/phase1_gate.py" in argv)
        results.append({"argv": argv, "returncode": result.returncode,
                        "stdout": result.stdout, "stderr": result.stderr})
    require(all(item["returncode"] == 0 for item in results), json.dumps(results, ensure_ascii=False))
    return results

def phase1_launch() -> object:
    diff = git("diff", "--numstat", "71c946401f21f894db0229158d22112bb74bbb74", "--",
               "deploy/accept_proxy.py", "deploy/blue_green_rollout.py")
    require(not diff.strip(), f"Изменён запуск Фазы 1: {diff}")
    return run_commands([["tools/phase1_gate.py", "--offline"]])

def lint_types_compile() -> object:
    return run_commands([["-m", "ruff", "check", *LINT],
                         ["-m", "basedpyright", "--level", "error", *TYPED],
                         ["tools/fleet_compile.py", "--check"]])

class Arguments(argparse.Namespace):
    offline: bool = False
    suite: str = "release"
    base: str = BASE
    json_out: Path | None = None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    _ = mode.add_argument("--offline", action="store_true")
    _ = mode.add_argument("--suite", choices=(*SUITES, "release"))
    _ = parser.add_argument("--base", default=BASE)
    _ = parser.add_argument("--json-out", type=Path)
    args = parser.parse_args(namespace=Arguments())
    runners: dict[str, Callable[[], object]] = {
        "structure": lambda: structure(args.base), "crosswalk": crosswalk,
        "imports": imports, "anti-wrapper": anti_wrapper, "phase1-launch": phase1_launch,
        "lint-types-compile": lint_types_compile,
        "contract-pytest": lambda: run_commands([["-m", "pytest", "-q", "tests/test_phase2_contract.py"]]),
    }
    checks: list[Check] = []
    for name in SUITES if args.offline or args.suite == "release" else (args.suite,):
        try:
            checks.append({"name": name, "status": "PASS", "details": runners[name]()})
        except (OSError, ValueError, RuntimeError, SyntaxError, RecursionError) as exc:
            checks.append({"name": name, "status": "FAIL", "details": str(exc)})
    passed = all(check["status"] == "PASS" for check in checks)
    report = json.dumps({"status": "PASS" if passed else "FAIL", "checks": checks},
                        ensure_ascii=False, indent=2) + "\n"
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        _ = args.json_out.write_text(report, encoding="utf-8")
    print(report, end="")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
