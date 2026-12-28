"""Ратчеты паритета execution-профилей: замороженные blob SHA-256 и AST-запрет ветвлений."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FROZEN_BLOB_SHA256: dict[str, str] = {
    "core/exec_loop_runner.py": "3a647026df41925f3f19cfc4a23722a3aca748180fbbae1d0e8330fa5a2e8677",
    "core/http_post_ingress.py": "d2e7d3084159a08d6c6c7206720f5a82f1c7b220b5fa0ed0a7d901e3b6c63014",
}

BASELINE_MAX_LOC: dict[str, int] = {
    "core/exec_loop_runner.py": 300,
    "core/http_post_ingress.py": 300,
    "core/http_post_dispatch.py": 746,
    "adapters/agy_adapter.py": 300,
    "adapters/stdio_drivers/agy_driver.py": 351,
    "adapters/stdio_resident_runtime.py": 335,
}

# Ветвление по конкретным именам агентов/моделей в core/ запрещено;
# декларативные ключи реестра capabilities не являются if-ветвлением.
_BANNED_AGENT_LITERALS: frozenset[str] = frozenset(
    {
        "agy",
        "agy-stream-json",
        "gemini",
        "gemini-helium",
        "gemini-4-neon",
        "claude",
        "claude-sonnet",
        "claude-opus",
        "gpt-6.2-sol",
        "gpt-6.1-sol",
        "muse",
        "msp-v1",
        "opencode",
        "opencode-acp",
        "qoder",
        "qoder-acp",
        "step-5",
        "deepseek",
    }
)


def _find_agent_branching(tree: ast.AST) -> list[str]:
    """Ищет сравнения с именами агентов/моделей внутри условных выражений."""
    violations: list[str] = []
    for node in ast.walk(tree):
        test: ast.AST | None = None
        if isinstance(node, (ast.If, ast.IfExp)):
            test = node.test
        elif isinstance(node, ast.Match):
            test = node.subject
        if test is None:
            continue
        for sub in ast.walk(test):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                lowered = sub.value.strip().lower()
                if lowered in _BANNED_AGENT_LITERALS:
                    lineno = getattr(node, "lineno", 0)
                    violations.append(f"line {lineno}: banned agent literal {sub.value!r} in branch")
    return violations


def test_frozen_files_raw_sha256() -> None:
    """Гарантирует побайтовую неизменность замороженных монолитов GRAFT-02."""
    for rel, expected in FROZEN_BLOB_SHA256.items():
        actual = hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
        assert actual == expected, f"frozen file modified: {rel} actual={actual} expected={expected}"


def test_baseline_monolith_loc_ratchet() -> None:
    """Проверяет отсутствие роста числа строк в отслеживаемых монолитах."""
    for rel, max_loc in BASELINE_MAX_LOC.items():
        path = ROOT / rel
        loc = len(path.read_text(encoding="utf-8").splitlines())
        assert loc <= max_loc, f"monolith grew: {rel} loc={loc} > max={max_loc}"


def test_core_exec_modules_no_agent_branching() -> None:
    """Запрещает условные ветвления по именам агентов/моделей в core/exec_*."""
    candidates = sorted(
        p for p in (ROOT / "core").glob("exec_*.py") if p.name != "exec_profile_capabilities.py"
    )
    assert candidates, "expected core/exec_*.py modules"
    errors: list[str] = []
    for path in candidates:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for msg in _find_agent_branching(tree):
            errors.append(f"{path.relative_to(ROOT)}: {msg}")
    assert errors == [], "\n".join(errors)


def test_ast_guard_catches_injected_agent_branch() -> None:
    """Самопроверка AST-ратчета: ловит внедрённую ветку if kind == 'agy'."""
    sample = ast.parse('def f(kind):\n    if kind == "agy":\n        return 1\n    return 0\n')
    violations = _find_agent_branching(sample)
    assert len(violations) == 1
    assert "agy" in violations[0]
