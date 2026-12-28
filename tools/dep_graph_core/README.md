# Python dependency graph

The graph uses Python 3.11+ and Git. Run either command from the project that
contains the tool, passing the path to the Git repository you want to scan.

```sh
PYTHONPATH=tools python3 -m dep_graph_core --repo /path/to/repo --paths src/app.py --json
python3 tools/dep_graph_core/cli.py --repo /path/to/repo --base HEAD~1 --head HEAD --json
```

With no explicit paths or head, the CLI compares the working tree with
the requested base or with `HEAD`, including untracked files that Git does
not ignore. With a base and head, it compares those commits to select
changed paths. Graph construction uses tracked files from the current
working tree in both cases. If the current revision or tracked Python
files differ from the explicit head, the report flags a snapshot mismatch.
L1 follows imports and scoped `conftest.py` files. L2 also follows loader
calls and Python path strings. The CLI defaults to L2 and direct mode.
Set `DEP_GRAPH_MODE=off` or `DEP_GRAPH_KILL_SWITCH=1` to request fallback.

```python
from dep_graph_core import build_graph, get_cached_graph

graph = build_graph("/path/to/repo")
tests = graph.affected_tests(["src/app.py"], layer="L2")

result = get_cached_graph("/path/to/repo", cache_dir="/path/to/private-cache")
tests = result.graph.affected_tests(["src/app.py"])
```

Pass `--cache-dir` to opt in on the CLI. Use a dedicated private directory.
The cache key includes working-tree file contents, and cache read or write
failures fall back to a fresh graph. Cache access refreshes the entry's
retention time. Cache access requires file locking and a directory path
without symlinks. Omit the CLI flag or pass `cache_dir=None` to disable caching.

The JSON report lists the reasons for fallback, including uncovered changes,
incomplete scans, unresolved L2 loaders, a snapshot mismatch, or a disabled
graph. For a change list without Python files, the CLI skips
graph construction and recommends fallback if the list has any paths.
Invalid arguments, mode settings, or Git failures return exit code 2.

The `skils` adapter supplies its own ownership index and adds its contract
edges and manifest policy around the core.
