#!/usr/bin/env python3
"""Офлайн-гейт контрактов и архитектуры Фазы 4."""
from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.phase2_gate import (  # noqa: E402
    BASE, Check, baseline_paths, command, components, git, import_names, require,
    run_commands,
)

MODULES = (
    "core/engine_profile.py", "core/zen_reload_route.py", "core/engine_runtime.py",
    "adapters/zen_state.py", "adapters/zen_config.py", "adapters/zen_runtime.py",
    "adapters/zen_adapter.py",
)
GATE = "scripts/phase4_gate.py"
ZEN_FILES = (*MODULES[3:], "core/zen_reload_route.py")
PHASE4_MODULE_NAMES = {m.rsplit(".", 1)[0].replace("/", ".") for m in MODULES}


def manifest() -> dict[str, object]:
    """Читает манифест без неявного допуска JSON другого типа."""
    value: object = json.loads((ROOT / "architecture/phase4_manifest.json").read_text(encoding="utf-8"))
    require(isinstance(value, dict), "Манифест должен быть JSON-объектом")
    return cast(dict[str, object], value)


def structure() -> object:
    data = manifest()
    require(data.get("phase4_modules") == list(MODULES), "Список phase4_modules")
    require(data.get("max_module_loc") == 300, "Лимит модуля должен быть 300 LOC")
    sizes: dict[str, int] = {}
    for name in (*MODULES, GATE):
        path = ROOT / name
        require(path.is_file(), f"Отсутствует {name}")
        sizes[name] = len(path.read_bytes().splitlines())
    require(all(size <= 300 for size in sizes.values()), f"Лимит LOC: {sizes}")
    require(sizes[GATE] <= 240, "Гейт превышает 240 LOC")
    grown: dict[str, int] = {}
    count = 0
    for name in baseline_paths(BASE):
        baseline = len(git("show", f"{BASE}:{name}").splitlines())
        if baseline > 300:
            count += 1
            path = ROOT / name
            if path.is_file() and (delta := len(path.read_bytes().splitlines()) - baseline) > 0:
                grown[name] = delta
    require(not grown, f"Выросшие монолиты: {grown}")
    return {"module_loc": sizes, "baseline_monoliths": count, "grown_monoliths": 0}


def validate_manifest() -> object:
    from adapters.zen_config import ZenConfigResolver
    from adapters.zen_state import (
        FORBIDDEN_LEGACY_ZEN_MODULES, STATIC_FALLBACK_MODELS, ZEN_DENYLIST,
        ZEN_DEPRECATED_ALIASES,
    )
    from core.engine_profile import (
        ENV_ZEN_IN_PROCESS_ENABLED, ZEN_ADAPTER_HEADER_ALLOWLIST,
        build_single_adapter_profile, parse_zen_in_process_enabled,
    )
    from core.zen_reload_route import RELOAD_PATHS

    data = manifest()
    require(data.get("schema") == "phase4-manifest/1", "Версия манифеста")
    require(data.get("phase4_modules") == list(MODULES), "Список модулей")
    require(data.get("max_module_loc") == 300, "Лимит LOC")
    require(data.get("forbidden_legacy_zen_modules") == list(FORBIDDEN_LEGACY_ZEN_MODULES),
            "Список legacy-модулей")
    require(data.get("allowed_response_headers") == sorted(ZEN_ADAPTER_HEADER_ALLOWLIST),
            "Allowlist заголовков")
    require(data.get("kill_switch_env") == ENV_ZEN_IN_PROCESS_ENABLED == "BRIDGE_ZEN_IN_PROCESS_ENABLED",
            "Kill switch env")
    require(data.get("default") is False and not parse_zen_in_process_enabled({}), "Kill switch default")
    profile = build_single_adapter_profile("opencode-zen")
    require(data.get("single_adapter_kind") == profile.adapter_kind, "Single adapter kind")
    require(data.get("auth_env_keys") == list(profile.auth_env_keys), "Auth env keys")
    mid = "glm-5.3-flash-free"
    require(mid in ZEN_DENYLIST and mid in ZEN_DEPRECATED_ALIASES, "GLM denylist/alias")
    require(mid not in {spec.model_id for spec in STATIC_FALLBACK_MODELS}, "GLM в fallback")
    require(ZEN_DEPRECATED_ALIASES[mid] == "deepseek-v4.1-flash-free", "GLM alias target")
    require(data.get("deployed_ahead_parity") == {
        "glm_5_3_flash_free_denylisted": True,
        "glm_5_3_flash_free_deprecated_alias": ZEN_DEPRECATED_ALIASES[mid],
        "standalone_proxy_none_supported": True,
        "reload_endpoint_paths": ["/v1/models/reload", "/models/reload"],
    }, "Deployed-ahead parity")
    require(RELOAD_PATHS == frozenset({"/v1/models/reload", "/models/reload"}), "Reload paths")
    # Явные отсутствующие пути исключают зависимость от локальных JSON-конфигов.
    absent = ROOT / "architecture/phase4_manifest.json" / "absent"
    resolver = ZenConfigResolver(ROOT, {"OPENCODE_ZEN_BRIDGE_STANDALONE_PROXY": "none"},
                                 dynamic_config_path=absent, catalog_path=absent)
    require(resolver.snapshot().standalone_proxy == "none", "standalone_proxy=none")
    require(data.get("invariants") == [f"M-MOD-I{i}" for i in range(1, 6)], "M-MOD invariants")
    return "Манифест и runtime-константы согласованы"


def imports_anti_wrapper() -> object:
    banned = {"bridges", "server", "zen_catalog", "sync_dsh_models", "zen_bridge",
              "socketserver", "HTTPServer", "ThreadingHTTPServer", "BaseHTTPRequestHandler"}
    for name in ZEN_FILES:
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        names = import_names(tree, name.rsplit("/", 1)[0].replace("/", "."))
        bad = {item for item in names if set(item.split(".")) & banned
               or item == "http.server" or item.startswith("http.server.")}
        require(not bad, f"Запрещённые импорты {name}: {sorted(bad)}")
    modules: dict[str, tuple[Path, str]] = {}
    for folder in ("core", "adapters"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            parts = path.relative_to(ROOT).with_suffix("").parts
            package = ".".join(parts[:-1])
            name = package if parts[-1] == "__init__" else ".".join(parts)
            modules[name] = path, package
    trees = {name: ast.parse(path.read_text(encoding="utf-8")) for name, (path, _) in modules.items()}
    for runtime in (True, False):
        graph = {name: import_names(trees[name], package, runtime) & modules.keys()
                 for name, (_, package) in modules.items()}
        cycles = [sorted(group) for group in components(graph)
                  if (len(group) > 1 or group[0] in graph[group[0]])
                  and (runtime or PHASE4_MODULE_NAMES.intersection(group))]
        require(not cycles, f"Циклические SCC ({'runtime' if runtime else 'phase4-full'}): {cycles}")
    return {"zen_files": len(ZEN_FILES), "modules": len(modules),
            "runtime_cyclic_scc": 0, "phase4_full_cyclic_scc": 0}


def phase2_regression() -> object:
    argv = [sys.executable, "scripts/phase2_gate.py", "--offline"]
    result = command(argv, clean_ci=True)
    details = {"argv": argv, "returncode": result.returncode,
               "stdout": result.stdout, "stderr": result.stderr}
    require(result.returncode == 0, json.dumps(details, ensure_ascii=False))
    report: object = json.loads(result.stdout)
    require(isinstance(report, dict) and cast(dict[str, object], report).get("status") == "PASS",
            f"Phase 2 не PASS: {details}")
    return details


def lint_types_compile() -> object:
    return run_commands([["-m", "ruff", "check", *MODULES, GATE],
                         ["-m", "basedpyright", "--level", "error", *MODULES, GATE],
                         ["tools/fleet_compile.py", "--check"]])


def zen_pytest() -> object:
    tests = ["tests/test_phase4_zen_contract.py", "tests/unit/test_phase4_zen_unit.py",
             "tests/test_phase4_zen_resilience.py"]
    selected = tests if all((ROOT / name).is_file() for name in tests) else ["tests/test_phase2_contract.py"]
    return run_commands([["-m", "pytest", "-q", "-p", "no:cacheprovider", *selected]])


class Arguments(argparse.Namespace):
    offline: bool = False
    json_out: Path | None = None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--offline", action="store_true", required=True)
    _ = parser.add_argument("--json-out", type=Path)
    args = parser.parse_args(namespace=Arguments())
    runners: dict[str, Callable[[], object]] = {
        "structure": structure, "manifest": validate_manifest,
        "imports-anti-wrapper": imports_anti_wrapper, "phase2-regression": phase2_regression,
        "lint-types-compile": lint_types_compile, "zen-pytest": zen_pytest,
    }
    checks: list[Check] = []
    for name, runner in runners.items():
        try:
            checks.append({"name": name, "status": "PASS", "details": runner()})
        except (OSError, ValueError, RuntimeError, SyntaxError, RecursionError, ImportError) as exc:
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
