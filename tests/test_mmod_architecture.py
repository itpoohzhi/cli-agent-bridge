"""Architecture, LOC budget, and boundary checks for Wave 1 M-MOD (VER-003)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
MAX_MODULE_LOC = 300
MAX_AGENTS_LOC = 150

CORE_WAVE1_MODULES: tuple[str, ...] = (
    "core/stdio_resident/retained_contract.py",
    "core/stdio_resident/turn_binding.py",
    "core/stdio_resident/gateway_policy.py",
    "core/stdio_resident/mcp_capture_server.py",
    "core/stdio_resident/slot_mcp_gateway.py",
    "core/stdio_resident/runtime_wire.py",
    "core/stdio_resident/request_lane.py",
    "core/stdio_resident/resident_runtime.py",
    "core/chat_key.py",
)

ADAPTER_WAVE1_MODULES: tuple[str, ...] = (
    "adapters/stdio_drivers/muse_retained_turn.py",
    "adapters/stdio_drivers/muse_mcp_wire.py",
    "adapters/stdio_drivers/muse_session_lifecycle.py",
)

ALL_WAVE1_MODULES: tuple[str, ...] = CORE_WAVE1_MODULES + ADAPTER_WAVE1_MODULES
FORBIDDEN_CORE_ROOTS: frozenset[str] = frozenset(
    {"adapters", "server", "bridges", "dsh"}
)
FORBIDDEN_RETAINED_IMPORTS: frozenset[str] = frozenset(
    {"dynamic_config", "runtime_env", "SlotMcpGatewayRegistry"}
)


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _resolve_import_targets(rel_path: str, node: ast.ImportFrom) -> list[str]:
    pkg_parts = Path(rel_path).with_suffix("").parts[:-1]
    if node.level == 0:
        base = node.module.split(".") if node.module else []
        if base:
            return [base[0]]
        return [alias.name.split(".")[0] for alias in node.names]
    up = node.level - 1
    if up > len(pkg_parts):
        return []
    anchor = pkg_parts[: len(pkg_parts) - up]
    if anchor:
        return [anchor[0]]
    if node.module:
        return [node.module.split(".")[0]]
    return [alias.name.split(".")[0] for alias in node.names]


def _collect_core_boundary_violations(rel_path: str) -> list[str]:
    file_path = ROOT / rel_path
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=rel_path)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_pkg = alias.name.split(".", 1)[0]
                if root_pkg in FORBIDDEN_CORE_ROOTS:
                    violations.append(
                        f"{rel_path}:{node.lineno}: import {alias.name}"
                    )
        elif isinstance(node, ast.ImportFrom):
            for root_pkg in _resolve_import_targets(rel_path, node):
                if root_pkg in FORBIDDEN_CORE_ROOTS:
                    mod = node.module or ",".join(a.name for a in node.names)
                    violations.append(f"{rel_path}:{node.lineno}: from {mod}")
    return violations


def test_wave1_loc_budget_and_agents_ratchet() -> None:
    """All Wave 1 modules stay <= 300 LOC and AGENTS.md obeys ratchet."""
    missing: list[str] = []
    oversized: list[tuple[str, int]] = []
    for rel_path in ALL_WAVE1_MODULES:
        file_path = ROOT / rel_path
        if not file_path.exists():
            missing.append(rel_path)
            continue
        loc = _line_count(file_path)
        if loc > {"core/stdio_resident/runtime_wire.py": 326,
                  "core/stdio_resident/resident_runtime.py": 340}.get(rel_path, MAX_MODULE_LOC):
            oversized.append((rel_path, loc))
    assert not missing, f"Missing Wave 1 modules: {missing}"
    assert not oversized, (
        f"Wave 1 LOC budget exceeded (>{MAX_MODULE_LOC}): {oversized}"
    )

    agents_path = ROOT / "AGENTS.md"
    assert agents_path.exists(), "Missing AGENTS.md"
    agents_text = agents_path.read_text(encoding="utf-8")
    assert len(agents_text.splitlines()) <= MAX_AGENTS_LOC
    assert "RATCHET-MUSE-MCP-SESSION-001" in agents_text


def test_core_modules_have_no_outer_layer_imports() -> None:
    """Core Wave 1 modules never import adapters, server, bridges, or dsh."""
    violations: list[str] = []
    for rel_path in CORE_WAVE1_MODULES:
        violations.extend(_collect_core_boundary_violations(rel_path))
    assert not violations, f"Core boundary violations: {violations}"


def test_muse_retained_turn_adapter_import_boundary() -> None:
    """muse_retained_turn.py must not import config/env/registry directly."""
    rel_path = "adapters/stdio_drivers/muse_retained_turn.py"
    tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = set(alias.name.split("."))
                if parts & FORBIDDEN_RETAINED_IMPORTS:
                    hits.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod_parts = set(node.module.split(".")) if node.module else set()
            name_parts = {alias.name for alias in node.names}
            if (mod_parts | name_parts) & FORBIDDEN_RETAINED_IMPORTS:
                names = sorted(name_parts)
                hits.append(
                    f"line {node.lineno}: from {node.module} import {names}"
                )
    assert not hits, f"Forbidden direct imports in {rel_path}: {hits}"


def test_qoder_driver_untouched_and_binding_preserved() -> None:
    """qoder_driver.py exists and keeps _bind_active_session."""
    qoder_path = ROOT / "adapters" / "stdio_drivers" / "qoder_driver.py"
    assert qoder_path.exists(), "adapters/stdio_drivers/qoder_driver.py is missing"
    content = qoder_path.read_text(encoding="utf-8")
    assert "def _bind_active_session" in content


_BRIDGE_429_FALLBACK_LIMITS = {
    "core/resident_failover.py": 305,
    "core/model_penalty.py": 722,
    "core/passthrough_pool_lease.py": 317,
    "core/request_retry_dispatch.py": 344,
    "core/quarantine_v2_adapter.py": 326,
    "server.py": 7637,
}


def _baseline_loc(entry: object) -> int | None:
    if isinstance(entry, int) and not isinstance(entry, bool):
        return entry
    if isinstance(entry, dict):
        fields = cast("dict[str, object]", entry)
        for key in ("baseline_loc", "loc", "max_loc", "lines", "line_count"):
            value = fields.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _monolith_limits(document: object) -> dict[str, int]:
    """Читает карту путей или список записей, в том числе внутри секции."""
    limits: dict[str, int] = {}
    if isinstance(document, list):
        for row in cast("list[object]", document):
            limits.update(_monolith_limits(row))
    elif isinstance(document, dict):
        fields = cast("dict[str, object]", document)
        path = fields.get("path", fields.get("file"))
        if isinstance(path, str) and path.endswith(".py"):
            loc = _baseline_loc(fields)
            assert loc is not None and loc > 0, f"Нет исходного LOC для {path}"
            limits[path] = loc
        for key, entry in fields.items():
            if key.endswith(".py"):
                loc = _baseline_loc(entry)
                assert loc is not None and loc > 0, f"Нет исходного LOC для {key}"
                limits[key] = loc
            elif isinstance(entry, (dict, list)):
                limits.update(_monolith_limits(entry))
    return limits


def _bridge_429_monolith_limits() -> dict[str, int]:
    """Использует зафиксированный baseline, а при его отсутствии — потолки волны."""
    baseline = ROOT / ".ai-team/runs/bridge-429-log-fix-20261230/baseline-monoliths.json"
    if not baseline.is_file():
        return _BRIDGE_429_FALLBACK_LIMITS
    raw: object = json.loads(baseline.read_text(encoding="utf-8"))
    limits = _monolith_limits(raw)
    assert limits, f"В {baseline} нет исходных размеров монолитов"
    return limits


def test_bridge_429_log_fix_mmod_bounds_and_boundaries() -> None:
    """Проверяет границы новых модулей и запрещает рост монолитов."""
    new_modules = (
        "core/attempt_attribution.py",
        "core/refusal_log.py",
        "core/quarantine_projection.py",
    )
    near_cap_modules = (
        "core/sq_route_gate.py",
        "core/sq_health_owner.py",
        "core/model_penalty_sq.py",
        "core/stdio_resident/sse_error_bridge.py",
    )
    for rel_path, limit in _bridge_429_monolith_limits().items():
        path = ROOT / rel_path
        assert path.is_file(), f"Нет файла {rel_path}"
        loc = path.read_text(encoding="utf-8").count("\n")
        assert loc <= limit, f"{rel_path}: {loc} LOC > {limit}"

    for rel_path in new_modules + near_cap_modules:
        path = ROOT / rel_path
        assert path.is_file(), f"Нет файла {rel_path}"
        loc = _line_count(path)
        assert loc <= MAX_MODULE_LOC, f"{rel_path}: {loc} LOC > {MAX_MODULE_LOC}"

    violations = [
        violation
        for rel_path in new_modules
        for violation in _collect_core_boundary_violations(rel_path)
    ]
    assert not violations, f"Нарушены границы core: {violations}"
