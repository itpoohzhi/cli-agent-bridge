from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AstViolation:
    rule: str
    path: str
    line: int
    detail: str


def measure_mccabe(node: ast.AST) -> int:
    branches = (
        ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler,
        ast.With, ast.AsyncWith, ast.IfExp, ast.Assert, ast.match_case,
    )
    count = 1
    for child in ast.walk(node):
        if isinstance(child, branches):
            count += 1
        elif isinstance(child, ast.comprehension):
            count += 1 + len(child.ifs)
    return count


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return ""


def _aliases(tree: ast.Module) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name.split(".")[0]] = (
                    item.name if item.asname else item.name.split(".")[0]
                )
        elif isinstance(node, ast.ImportFrom):
            for item in node.names:
                aliases[item.asname or item.name] = (
                    f"{'.' * node.level}{node.module or ''}.{item.name}"
                ).lstrip(".")
    return aliases


def _resolved(node: ast.AST, aliases: dict[str, str]) -> str:
    name = _name(node)
    root, separator, tail = name.partition(".")
    return aliases.get(root, root) + (separator + tail if separator else "")


def extract_imports(tree: ast.Module) -> tuple[list[str], list[AstViolation]]:
    imports: list[str] = []
    violations: list[AstViolation] = []
    aliases = _aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            imports.append(module)
            imports.extend(
                f"{module}{'' if module.endswith('.') else '.'}{item.name}"
                for item in node.names
            )
        elif isinstance(node, ast.Call):
            name = _resolved(node.func, aliases)
            if name in {"__import__", "builtins.__import__", "importlib.import_module"}:
                violations.append(
                    AstViolation("UNKNOWN_IMPORT", "", node.lineno, name)
                )
    return sorted(set(imports)), sorted(violations, key=lambda item: item.line)


def _read(path: Path) -> tuple[str, ast.Module]:
    source = path.read_text(encoding="utf-8")
    return source, ast.parse(source, filename=str(path))


def _violation(rule: str, path: Path, line: int, detail: str) -> AstViolation:
    return AstViolation(rule, path.as_posix(), line, detail)


def _function_metrics(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[int, int, int]:
    start = min([node.lineno, *(item.lineno for item in node.decorator_list)])
    length = (node.end_lineno or node.lineno) - start + 1
    args = node.args
    count = len(args.posonlyargs) + len(args.args) + len(args.kwonlyargs)
    return length, count, measure_mccabe(node)


def check_module_caps(
    path: Path,
    max_lines: int = 300,
    max_fn_lines: int = 40,
    max_args: int = 5,
    max_cc: int = 10,
) -> list[AstViolation]:
    source, tree = _read(path)
    violations: list[AstViolation] = []
    length = len(source.splitlines())
    if length > max_lines:
        violations.append(_violation("MODULE_LINES", path, 1, str(length)))
    limits = (
        ("FUNCTION_LINES", max_fn_lines),
        ("FUNCTION_ARGS", max_args),
        ("FUNCTION_CC", max_cc),
    )
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for (rule, limit), value in zip(limits, _function_metrics(node), strict=True):
            if value > limit:
                detail = f"{node.name}: {value} > {limit}"
                violations.append(_violation(rule, path, node.lineno, detail))
    return violations


def _matches(module: str, forbidden: str) -> bool:
    module = module.lstrip(".")
    forbidden = forbidden.lstrip(".")
    return module == forbidden or module.startswith(forbidden + ".")


def check_forbidden_imports(
    path: Path, forbidden: frozenset[str],
) -> list[AstViolation]:
    _, tree = _read(path)
    imports, unknown = extract_imports(tree)
    violations = [
        _violation(item.rule, path, item.line, item.detail) for item in unknown
    ]
    for module in imports:
        if any(_matches(module, item) for item in sorted(forbidden)):
            violations.append(_violation("FORBIDDEN_IMPORT", path, 1, module))
    return violations


def _allowed(path: Path, owners: tuple[str, ...]) -> bool:
    name = path.as_posix()
    return any(name == owner or name.endswith("/" + owner) for owner in owners)


def _assignment_pairs(tree: ast.Module) -> list[tuple[ast.AST, ast.AST]]:
    pairs: list[tuple[ast.AST, ast.AST]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            pairs.extend((target, node.value) for target in node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            if node.value is not None:
                pairs.append((node.target, node.value))
    return pairs


def _propagate_aliases(tree: ast.Module) -> dict[str, str]:
    aliases = _aliases(tree)
    pairs = _assignment_pairs(tree)
    for _ in range(len(pairs) + 1):
        changed = False
        for target, value in pairs:
            resolved = _resolved(value, aliases)
            relevant = resolved.startswith(("os.environ", "runtime_state"))
            relevant = relevant or "_fds" in resolved.split(".")
            if isinstance(target, ast.Name) and relevant:
                if aliases.get(target.id) != resolved:
                    aliases[target.id] = resolved
                    changed = True
        if not changed:
            break
    return aliases


def check_alias_env_access(path: Path) -> list[AstViolation]:
    owners = (
        "runtime_state/config.py",
        "agy_docker/contracts.py",
        "agy_docker/launch.py",
        "agy_docker/paths.py",
        "agy_runtime/docker_slot_runtime.py",
    )
    if _allowed(path, owners) or "tests" in path.parts:
        return []
    _, tree = _read(path)
    aliases = _propagate_aliases(tree)
    violations: list[AstViolation] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)):
            if _matches(_resolved(node, aliases), "os.environ"):
                violations.append(
                    _violation("ENV_ACCESS", path, node.lineno, "os.environ")
                )
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            if any(item.name == "environ" for item in node.names):
                violations.append(
                    _violation("ENV_ACCESS", path, node.lineno, "os.environ alias")
                )
    return sorted(set(violations), key=lambda item: (item.line, item.detail))


def _mutation_targets(tree: ast.Module) -> list[ast.AST]:
    targets: list[ast.AST] = []
    mutators = {
        "add", "append", "clear", "discard", "extend", "insert", "pop",
        "popitem", "remove", "reverse", "setdefault", "sort", "update",
        "__setitem__", "__delitem__", "__setattr__", "__delattr__",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets.extend(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            targets.append(node.target)
        elif isinstance(node, ast.Delete):
            targets.extend(node.targets)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in mutators:
                targets.append(node.func.value)
            elif _name(node.func) in {"setattr", "delattr"} and len(node.args) >= 2:
                attribute = node.args[1]
                if isinstance(attribute, ast.Constant) and isinstance(attribute.value, str):
                    targets.append(
                        ast.Attribute(
                            value=node.args[0], attr=attribute.value,
                            ctx=ast.Store(), lineno=node.lineno,
                        )
                    )
    return targets


def _private_target(node: ast.AST, aliases: dict[str, str]) -> bool:
    for child in ast.walk(node):
        name = _resolved(child, aliases)
        parts = name.split(".")
        if "_fds" in parts:
            return True
        if parts[0] == "runtime_state":
            if any(part.startswith("_") for part in parts[1:]):
                return True
    return False


def check_external_state_mutation(path: Path) -> list[AstViolation]:
    owners = ("runtime_state/fd_walk.py", "runtime_state/filesystem.py")
    if _allowed(path, owners):
        return []
    _, tree = _read(path)
    aliases = _propagate_aliases(tree)
    return [
        _violation(
            "EXTERNAL_STATE_MUTATION", path, getattr(target, "lineno", 0), ast.unparse(target)
        )
        for target in _mutation_targets(tree)
        if _private_target(target, aliases)
    ]


def _cycle_from(start: str, edges: dict[str, list[str]]) -> list[str]:
    path = [start]
    active = {start: 0}
    stack = [iter(sorted(edges.get(start, [])))]
    while stack:
        child = next(stack[-1], None)
        if child is None:
            stack.pop()
            active.pop(path.pop())
        elif child in active:
            return path[active[child]:]
        else:
            active[child] = len(path)
            path.append(child)
            stack.append(iter(sorted(edges.get(child, []))))
    return []


def check_dag_acyclic(edges: dict[str, list[str]]) -> list[str]:
    nodes = set(edges).union(*(set(children) for children in edges.values()))
    for node in sorted(nodes):
        cycle = _cycle_from(node, edges)
        if cycle:
            return cycle
    return []
