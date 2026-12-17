"""AST & runtime DAG invariants: no new core->adapters imports, no dead contracts, DI seam."""

from __future__ import annotations

import ast
import io
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters import ADAPTER_KINDS, passthrough_adapter  # noqa: E402
from core import adapter_kinds_registry, fleet_compiler, passthrough_types  # noqa: E402

_FORBIDDEN_RUNTIME_DEPS = frozenset(
    {"pydantic", "jsonschema", "fastapi", "httpx", "aiohttp", "requests"}
)
_NEW_CORE_MODULES = (
    "core/contracts_v1.py",
    "core/contract_shadow.py",
    "core/error_taxonomy.py",
    "core/passthrough_types.py",
    "core/adapter_kinds_registry.py",
)


def _import_targets(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _prod_python_files() -> list[Path]:
    files: list[Path] = []
    for folder in ("core", "adapters", "bridges", "tools", "scripts"):
        base = ROOT / folder
        if base.is_dir():
            files.extend(
                p
                for p in sorted(base.rglob("*.py"))
                if "tests" not in p.relative_to(ROOT).parts
            )
    for top in ("server.py", "fleet_check.py"):
        if (ROOT / top).is_file():
            files.append(ROOT / top)
    return files


def test_dead_adapter_contract_deleted_and_unreferenced() -> None:
    assert not (ROOT / "core/adapter_contract.py").exists()
    refs = [
        str(p.relative_to(ROOT))
        for p in _prod_python_files()
        if any(
            imp == "core.adapter_contract" or imp.startswith("core.adapter_contract.")
            for imp in _import_targets(p)
        )
    ]
    assert refs == []


def test_no_new_core_to_adapters_reverse_imports() -> None:
    violations: list[str] = []
    for path in sorted((ROOT / "core").rglob("*.py")):
        for imp in sorted(_import_targets(path)):
            if imp == "adapters" or imp.startswith("adapters."):
                violations.append(f"{path.relative_to(ROOT)} -> {imp}")
    # Snapshot 2026-12-17: probe construction and resident admission still depend
    # on adapter transport contracts. Preserve compatibility until DI is extracted.
    allowed = {
        'core/exec_profile_resident.py -> adapters.stdio_drivers.pool_slot_alignment',
        'core/exec_profile_resident.py -> adapters.stdio_drivers.pool_slot_alignment.effective_active_cap',
        'core/exec_profile_resident.py -> adapters.stdio_drivers.qoder_admission',
        'core/exec_profile_resident.py -> adapters.stdio_drivers.qoder_admission.GATE',
        'core/exec_profile_resident.py -> adapters.stdio_resident_runtime',
        'core/exec_profile_resident.py -> adapters.stdio_resident_runtime.ResidentTrustConfig',
        'core/exec_profile_resident.py -> adapters.stdio_resident_runtime.build_resident_envelope_from_chat',
        'core/sq_probe_runner.py -> adapters.stdio_resident_adapter',
        'core/sq_probe_runner.py -> adapters.stdio_resident_adapter.StdioResidentAdapter',
        'core/sq_probe_runner.py -> adapters.stdio_resident_delta',
        'core/sq_probe_runner.py -> adapters.stdio_resident_delta.stream_assembled_deltas',
        'core/sq_probe_runner.py -> adapters.stdio_resident_runtime',
        'core/sq_probe_runner.py -> adapters.stdio_resident_runtime.ResidentTrustConfig',
    }
    assert set(violations) <= allowed


def test_every_core_contract_module_has_production_consumer() -> None:
    prod_files = _prod_python_files()
    imports_by_file = {p: _import_targets(p) for p in prod_files}
    contract_files = sorted((ROOT / "core").glob("*contract*.py"))
    assert contract_files, "expected core/*contract*.py modules"

    orphans: list[str] = []
    for cpath in contract_files:
        mod = "core." + cpath.stem
        stem = cpath.stem
        consumers = [
            p
            for p, imps in imports_by_file.items()
            if p != cpath
            and any(
                imp == mod or imp.startswith(mod + ".") or imp == f"core.{stem}"
                for imp in imps
            )
        ]
        if not consumers:
            orphans.append(str(cpath.relative_to(ROOT)))
    assert orphans == []


@pytest.mark.parametrize("rel", _NEW_CORE_MODULES)
def test_new_core_modules_have_no_forbidden_runtime_deps(rel: str) -> None:
    roots = {imp.split(".", 1)[0] for imp in _import_targets(ROOT / rel)}
    assert roots.isdisjoint(_FORBIDDEN_RUNTIME_DEPS), (
        rel,
        roots & _FORBIDDEN_RUNTIME_DEPS,
    )


def test_passthrough_adapter_reexports_core_passthrough_types() -> None:
    assert passthrough_adapter.ClientGone is passthrough_types.ClientGone
    assert (
        passthrough_adapter.UpstreamBodyTooLarge
        is passthrough_types.UpstreamBodyTooLarge
    )
    assert passthrough_adapter.iter_sse_events is passthrough_types.iter_sse_events
    buf = io.BytesIO(b"data: hello\n\n")
    events = list(passthrough_adapter.iter_sse_events(buf.readline, 1024))
    assert events == [(b"data: hello\n\n", "hello")]


def test_adapter_kinds_registry_di_seam_and_bootstrap() -> None:
    original = dict(ADAPTER_KINDS)
    try:
        adapter_kinds_registry.clear_adapter_kinds()
        assert adapter_kinds_registry.is_adapter_kinds_registered() is False
        with pytest.raises(adapter_kinds_registry.AdapterKindsNotRegisteredError):
            adapter_kinds_registry.get_adapter_kinds(allow_bootstrap=False)

        fake = {"custom": object}
        adapter_kinds_registry.register_adapter_kinds(fake)
        assert dict(fleet_compiler.default_kinds()) == fake

        adapter_kinds_registry.clear_adapter_kinds()
        adapter_kinds_registry.register_adapter_kinds_loader(lambda: original)
        assert set(fleet_compiler.default_kinds()) == set(original)
    finally:
        adapter_kinds_registry.register_adapter_kinds(original)
