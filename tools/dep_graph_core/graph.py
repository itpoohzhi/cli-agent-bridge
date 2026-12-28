"""Граф зависимостей между отслеживаемыми Python-файлами."""

from __future__ import annotations

import ast
import posixpath
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from importlib.util import resolve_name
from pathlib import Path, PurePosixPath
from typing import Unpack

from .io_safe import (
    SourceSnapshotOptions,
    list_tracked_files,
    regular_repo_file,
    resolve_source_snapshot,
)
from .models import LAYERS, GraphHooks, GraphPayload, ScanFailure, is_test_file

__all__ = ["DependencyGraph", "build_graph", "list_tracked_files", "regular_repo_file"]

LOADER = re.compile(r"load|import|neighbor|sibling|spec_from", re.IGNORECASE)
LOADER_ARGS: dict[str, tuple[int, tuple[str, ...]]] = {
    name: (0, ("name", "module", "path"))
    for name in ("__import__", "_load_module", "_load_script", "import_module", "load_module", "load_script")
}
LOADER_ARGS["spec_from_file_location"] = (1, ("location",))
_DEFAULT_HOOKS = GraphHooks()


def _loader_arg(node: ast.Call, position: int, names: tuple[str, ...]) -> str | None:
    value = next((kw.value for kw in node.keywords if kw.arg in names), None)
    if value is None and len(node.args) > position:
        value = node.args[position]
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None


def _edge_layers() -> dict[str, dict[str, set[str]]]:
    return {layer: defaultdict(set) for layer in LAYERS}


def _resolve_owners(
    tracked: Sequence[str], files: Sequence[str], hooks: GraphHooks,
) -> tuple[set[str], dict[str, str], dict[str, str]]:
    """Для ошибок чтения сохраняем и владельцев недоступных файлов."""
    if hooks.owners_for_tracked is None:
        return set(), dict.fromkeys(files, ""), {}
    owners, all_paths = hooks.owners_for_tracked(tracked, [rel for rel in tracked if rel.endswith(".py")])
    return owners, {rel: all_paths.get(rel, "") for rel in files}, all_paths


class DependencyGraph:
    def __init__(
        self, repo: Path, tracked_files: Sequence[str], hooks: GraphHooks = _DEFAULT_HOOKS,
        **source_options: Unpack[SourceSnapshotOptions],
    ) -> None:
        started = time.perf_counter()
        repo = repo.resolve()
        snapshot = resolve_source_snapshot(repo, tracked_files, **source_options)
        files = [rel for rel in tracked_files if rel in snapshot.sources]
        self._init_index(repo, tracked_files, files, hooks.is_test)
        self.owners: set[str]
        self.owner: dict[str, str]
        self.owners, self.owner, all_paths = _resolve_owners(tracked_files, files, hooks)
        self.deps: dict[str, dict[str, set[str]]] = _edge_layers()
        self.edge_kinds: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.stats: Counter[str] = Counter({"duplicate_stems": len(self.duplicate_stems)})
        self.unresolved_dyn: list[tuple[str, int, str]] = []
        self.scan_failures: list[ScanFailure] = []
        for failure in snapshot.failures:
            self._record_failure(failure.path, failure.kind, all_paths.get(failure.path, ""), failure.detail)
        self._scan_all(snapshot.sources)
        self._add_conftest()
        self.build_s: float = time.perf_counter() - started
        self._reverse_edges()

    def _init_index(
        self, repo: Path, tracked: Sequence[str], files: list[str], is_test: Callable[[str], bool] | None,
    ) -> None:
        self.repo: Path = repo
        self.tracked: list[str] = list(tracked)
        self.files: list[str] = files
        self.index: set[str] = set(files)
        self._is_test: Callable[[str], bool] = is_test or (lambda rel: is_test_file(PurePosixPath(rel).name))
        self.by_stem: dict[str, list[str]] = defaultdict(list)
        for rel in files:
            path = PurePosixPath(rel)
            stem = path.parent.name if path.stem == "__init__" else path.stem
            self.by_stem[stem].append(rel)
        self.duplicate_stems: dict[str, tuple[str, ...]] = {k: tuple(v) for k, v in self.by_stem.items() if len(v) > 1}
        self.diagnostics: list[str] = [
            f"{rel}: not a regular file" for rel in tracked if rel.endswith(".py") and rel not in self.index
        ]

    def _reverse_edges(self) -> None:
        self.rev: dict[str, dict[str, set[str]]] = _edge_layers()
        for layer in LAYERS:
            for source, targets in self.deps[layer].items():
                for target in targets:
                    self.rev[layer][target].add(source)

    @classmethod
    def from_payload(
        cls, repo: Path, tracked: Sequence[str], payload: GraphPayload, hooks: GraphHooks = _DEFAULT_HOOKS,
    ) -> DependencyGraph:
        """Восстановить индексы и обратные рёбра из сохранённого состояния."""
        graph = cls.__new__(cls)
        graph._init_index(repo.resolve(), tracked, payload.files, hooks.is_test)
        graph.owners, graph.owner, _ = _resolve_owners(tracked, payload.files, hooks)
        graph.deps = _edge_layers()
        for layer in LAYERS:
            graph.deps[layer].update((src, set(dst)) for src, dst in payload.deps[layer].items())
        kinds_by_edge = {(src, dst): set(kinds) for src, dst, kinds in payload.edge_kinds}
        graph.edge_kinds = defaultdict(set, kinds_by_edge)
        graph.stats = Counter(payload.stats)
        graph.unresolved_dyn = payload.unresolved_dyn
        graph.scan_failures = payload.scan_failures
        graph.build_s = payload.build_s
        graph._reverse_edges()
        return graph

    def _resolve(self, src: str, stem: str) -> set[str]:
        candidates = [rel for rel in self.by_stem.get(stem, ()) if rel != src]
        if not candidates:
            return set()
        here = PurePosixPath(src).parent
        same = [c for c in candidates if PurePosixPath(c).parent == here]
        owner = self.owner[src]
        own = [c for c in candidates if self.owner[c] == owner] if owner else []
        selected = same or own or candidates
        if len(selected) > 1:
            self.stats["ambiguous_refs"] += 1
        return set(selected)

    def _add_targets(self, src: str, targets: Iterable[str], layer: str, kind: str) -> None:
        for target in targets:
            for current in LAYERS[LAYERS.index(layer) :]:
                self.deps[current][src].add(target)
                self.edge_kinds[(src, target)].add(kind)

    def _exact_modules(self, src: str, module: str, level: int) -> tuple[set[str], set[str]]:
        parents = PurePosixPath(src).parent.parts
        parts = parents[: len(parents) - level + 1] if level else ()
        parts += tuple(filter(None, module.split(".")))
        if not parts or level > len(parents):
            return set(), set()
        package = PurePosixPath(*parts)
        leaf_paths = {(package / "__init__.py").as_posix()}
        if module:
            leaf_paths.add(package.with_suffix(".py").as_posix())
        init_paths = ((parent / "__init__.py").as_posix() for parent in package.parents[:-1])
        return self.index.intersection(leaf_paths), self.index.intersection(init_paths)

    def _exact_path(self, src: str, value: str) -> set[str]:
        normalized = posixpath.normpath(value)
        local = posixpath.normpath(str(PurePosixPath(src).parent / normalized))
        return {c for c in (normalized, local) if c in self.index and c != src}

    def _add_import(self, src: str, module: str, level: int = 0, kind: str = "import") -> bool:
        layer = "L2" if kind == "loader" else "L1"
        leaf_matches, init_matches = self._exact_modules(src, module, level)
        if not leaf_matches and not level:
            *parents, stem = module.split(".")
            for parent in filter(None, parents):
                init_matches.update(self._resolve(src, parent))
            leaf_matches = self._resolve(src, stem) if stem else leaf_matches
        self._add_targets(src, (leaf_matches | init_matches) - {src}, layer, kind)
        return bool(leaf_matches - {src})

    def _record_failure(self, rel: str, kind: str, owner: str, detail: str) -> None:
        self.stats[kind] += 1
        self.scan_failures.append(ScanFailure(rel, kind, owner, detail))

    def _scan_all(self, sources: Mapping[str, bytes]) -> None:
        for rel in self.files:
            try:
                tree = ast.parse(sources[rel])
            except (SyntaxError, ValueError) as exc:
                self._record_failure(rel, "syntax_error", self.owner[rel], type(exc).__name__)
            except RecursionError:
                self._record_failure(rel, "recursion_error", self.owner[rel], "RecursionError")
            else:
                self.stats["parsed"] += 1
                self._scan_tree(rel, tree)

    def _scan_tree(self, rel: str, tree: ast.AST) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    _ = self._add_import(rel, alias.name)
            elif isinstance(node, ast.ImportFrom):
                self._scan_import_from(rel, node)
            elif isinstance(node, ast.Call):
                self._scan_call(rel, node)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                self._scan_string(rel, node.value)

    def _scan_import_from(self, rel: str, node: ast.ImportFrom) -> None:
        module = node.module or ""
        _ = self._add_import(rel, module, node.level)
        last = module.rsplit(".", 1)[-1]
        for alias in node.names:
            name = f"{module}.{alias.name}" if module else alias.name
            leaf_matches, init_matches = self._exact_modules(rel, name, node.level)
            if not leaf_matches and not node.level:
                candidates = self.by_stem.get(alias.name, ())
                if any(PurePosixPath(c).parent.name == last for c in candidates):
                    leaf_matches = self._resolve(rel, alias.name)
            self._add_targets(rel, (leaf_matches | init_matches) - {rel}, "L1", "import")

    def _scan_call(self, rel: str, node: ast.Call) -> None:
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else ""
        if isinstance(fn, ast.Name):
            name = fn.id
        if not LOADER.search(name):
            return
        if name in LOADER_ARGS:
            self.stats["loader_calls"] += 1
            position, names = LOADER_ARGS[name]
            value = _loader_arg(node, position, names)
            if value is None or not self._link_loader(rel, name, value, node):
                self.stats["loader_calls_no_literal"] += 1
                self.unresolved_dyn.append((rel, node.lineno, name))
            return
        for arg in node.args:
            for child in ast.walk(arg):
                if isinstance(child, ast.Constant) and isinstance(child.value, str):
                    self._add_loader_value(rel, child.value)

    def _link_loader(self, rel: str, name: str, value: str, node: ast.Call) -> bool:
        if name != "import_module" or not value.startswith("."):
            self._add_loader_value(rel, value)
            return True
        package = _loader_arg(node, 1, ("package",))
        if not package:
            return False
        try:
            module = resolve_name(value, package)
        except ImportError:
            return False
        return self._add_import(rel, module, kind="loader")

    def _add_loader_value(self, rel: str, value: str, kind: str = "loader") -> None:
        if not (value.endswith(".py") or "/" in value):
            _ = self._add_import(rel, value, kind=kind)
            return
        if exact := self._exact_path(rel, value):
            self._add_targets(rel, exact, "L2", kind)
        elif PurePosixPath(value).suffix in ("", ".py"):
            stem = value.rsplit("/", 1)[-1].removesuffix(".py")
            self._add_targets(rel, self._resolve(rel, stem), "L2", kind)

    def _scan_string(self, rel: str, value: str) -> None:
        if value.endswith(".py") and "\n" not in value and len(value) < 200:
            self._add_loader_value(rel, value, "path_string")

    def _add_conftest(self) -> None:
        for rel in filter(self._is_test, self.files):
            for parent in PurePosixPath(rel).parents:
                name = (parent / "conftest.py").as_posix()
                if name in self.owner:
                    self._add_targets(rel, (name,), "L1", "conftest")

    def affected(self, changed: Sequence[str], layer: str) -> set[str]:
        seen = set(changed)
        stack = list(seen)
        while stack:
            for parent in self.rev[layer].get(stack.pop(), ()):
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        return seen

    def _tests_in(self, reached: Iterable[str]) -> set[str]:
        return {rel for rel in reached if rel in self.index and self._is_test(rel)}

    def affected_tests(self, changed: Sequence[str], layer: str = "L2") -> set[str]:
        return self._tests_in(self.affected(changed, layer))


def build_graph(
    repo: str | Path, *, tracked_files: Sequence[str] | None = None,
    is_test: Callable[[str], bool] | None = None,
    owner_index: Callable[[Sequence[str], Sequence[str]], dict[str, str]] | None = None,
) -> DependencyGraph:
    """Построить граф рабочего дерева по отслеживаемым путям."""
    root = Path(repo).resolve()
    tracked = list_tracked_files(root) if tracked_files is None else tracked_files
    if owner_index is None:
        return DependencyGraph(root, tracked, GraphHooks(is_test=is_test))

    def owners_for_tracked(paths: Sequence[str], files: Sequence[str]) -> tuple[set[str], dict[str, str]]:
        owners = owner_index(paths, files)
        return set(owners.values()) - {""}, owners

    return DependencyGraph(root, tracked, GraphHooks(owners_for_tracked, is_test))
