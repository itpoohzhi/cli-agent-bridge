"""Phase 1 architecture, purity, monolith-shrink, and shell-safety guard tests."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

PURE_CORE_MODULES: tuple[str, ...] = (
    "core/bridge_env_schema.py",
    "core/bridge_config_domain.py",
    "core/bridge_layout.py",
    "core/retirement_contract.py",
)

FORBIDDEN_CORE_IMPORTS: frozenset[str] = frozenset({
    "os",
    "subprocess",
    "socket",
    "urllib",
    "http",
    "adapters",
    "deploy",
    "tools",
    "sqlite3",
    "shutil",
})

PHASE1_NEW_MODULES: tuple[str, ...] = (
    "core/bridge_env_schema.py",
    "core/bridge_config_domain.py",
    "core/bridge_layout.py",
    "core/retirement_contract.py",
    "adapters/bridge_env_io.py",
    "adapters/bridge_runtime_receipt.py",
    "deploy/generation_invariants.py",
    "deploy/bridge_launch_command.py",
    "deploy/bridge_start.py",
    "deploy/rollout_transaction.py",
    "deploy/rollout_driver.py",
    "deploy/retirement_reachability.py",
    "deploy/phase1_preparation.py",
    "deploy/phase1_rollback.py",
)

MAX_NEW_MODULE_LOC = 300
BLUE_GREEN_ROLLOUT_MAX_LOC = 5
BLUE_GREEN_ROLLOUT_BASELINE_LOC = 304

DEPRECATED_BRIDGE_DIRS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bridges/muse-bridge", ("DEPRECATED.md", "server.py", "muse_runtime")),
    ("bridges/claude-p-bridge", ("DEPRECATED.md", "server.py")),
)

START_SCRIPTS: tuple[str, ...] = (
    "start.sh",
    "bridges/agy-bridge/start.sh",
)

_FORBIDDEN_SHELL_EXEC_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:source|\.|eval)\s+.*BRIDGE_COMMON_ENV_FILE"
)
_GENERIC_SOURCE_EVAL_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:source|eval)(?:\s|$)"
)


def _imported_root_modules(tree: ast.AST) -> set[str]:
    """Collect all top-level imported module names from an AST."""
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".", 1)[0])
    return imported


def _count_loc(path: Path) -> int:
    """Count lines of code (total newline-delimited lines) in a UTF-8 file."""
    return len(path.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize("rel_path", PURE_CORE_MODULES)
def test_core_domain_modules_have_zero_forbidden_imports(rel_path: str) -> None:
    """Pure Phase 1 core modules must not import OS, I/O, network, or outer layers."""
    module_path = REPO_ROOT / rel_path
    assert module_path.is_file(), f"missing core module: {rel_path}"
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=rel_path)

    imported = _imported_root_modules(tree)
    violations = sorted(imported & FORBIDDEN_CORE_IMPORTS)
    assert violations == [], f"{rel_path} has forbidden imports: {violations}"

    # Guard against bypassing static import checks via dynamic __import__.
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "__import__", f"{rel_path} uses dynamic __import__"


@pytest.mark.parametrize("rel_path", PHASE1_NEW_MODULES)
def test_phase1_new_python_modules_within_300_loc(rel_path: str) -> None:
    """All new Phase 1 modules must remain modular (<= 300 LOC)."""
    module_path = REPO_ROOT / rel_path
    assert module_path.is_file(), f"missing Phase 1 module: {rel_path}"
    loc = _count_loc(module_path)
    assert loc <= MAX_NEW_MODULE_LOC, (
        f"{rel_path} has {loc} LOC, exceeding {MAX_NEW_MODULE_LOC} LOC ceiling"
    )


def test_blue_green_rollout_shrank_to_thin_facade() -> None:
    """`deploy/blue_green_rollout.py` shrank from 304 LOC to <= 5 physical lines (CLM-12)."""
    facade_path = REPO_ROOT / "deploy" / "blue_green_rollout.py"
    assert facade_path.is_file(), "deploy/blue_green_rollout.py is missing"
    loc = len(facade_path.read_bytes().splitlines())
    assert loc < BLUE_GREEN_ROLLOUT_BASELINE_LOC
    assert loc <= BLUE_GREEN_ROLLOUT_MAX_LOC, (
        f"deploy/blue_green_rollout.py has {loc} physical lines "
        f"(must be <= {BLUE_GREEN_ROLLOUT_MAX_LOC})"
    )

    tree = ast.parse(facade_path.read_text(encoding="utf-8"), filename=str(facade_path))
    imported_submodules = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    assert "deploy.rollout_driver" in imported_submodules
    assert "deploy.rollout_transaction" in imported_submodules


@pytest.mark.parametrize(("rel_dir", "expected_entries"), DEPRECATED_BRIDGE_DIRS)
def test_deprecated_bridge_dirs_preserved_with_deprecation_notice(
    rel_dir: str,
    expected_entries: tuple[str, ...],
) -> None:
    """Retired duplicate bridge directories stay preserved on disk with `DEPRECATED.md`."""
    bridge_dir = REPO_ROOT / rel_dir
    assert bridge_dir.is_dir(), f"deprecated bridge dir missing: {rel_dir}"

    deprecated_md = bridge_dir / "DEPRECATED.md"
    assert deprecated_md.is_file(), f"missing deprecation notice: {rel_dir}/DEPRECATED.md"
    assert deprecated_md.read_text(encoding="utf-8").strip(), (
        f"{rel_dir}/DEPRECATED.md must not be empty"
    )

    for entry in expected_entries:
        assert (bridge_dir / entry).exists(), (
            f"expected preserved artifact {rel_dir}/{entry} is missing"
        )


@pytest.mark.parametrize("rel_script", START_SCRIPTS)
def test_start_scripts_never_source_or_eval_common_env(rel_script: str) -> None:
    """`start.sh` and `bridges/agy-bridge/start.sh` must never source/eval `BRIDGE_COMMON_ENV_FILE`."""
    script_path = REPO_ROOT / rel_script
    assert script_path.is_file(), f"missing start script: {rel_script}"
    lines = script_path.read_text(encoding="utf-8").splitlines()

    active_lines: list[tuple[int, str]] = []
    for lineno, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        active_lines.append((lineno, stripped))
        assert not _FORBIDDEN_SHELL_EXEC_RE.search(stripped), (
            f"{rel_script}:{lineno} sources/evals BRIDGE_COMMON_ENV_FILE: {stripped!r}"
        )
        if "BRIDGE_COMMON_ENV_FILE" in stripped:
            assert not _GENERIC_SOURCE_EVAL_RE.search(stripped), (
                f"{rel_script}:{lineno} uses source/eval near BRIDGE_COMMON_ENV_FILE: {stripped!r}"
            )
            assert not re.search(r"\b(?:source|eval)\b", stripped), (
                f"{rel_script}:{lineno} invokes source/eval with BRIDGE_COMMON_ENV_FILE: {stripped!r}"
            )

    assert any("bridge_start.py" in text for _, text in active_lines), (
        f"{rel_script} must delegate common env loading to deploy/bridge_start.py"
    )
