# pyright: strict
"""Read structural production configuration without importing or executing it."""

from __future__ import annotations

import ast
import json
import plistlib
import re
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import yaml

from core.retirement_contract import (
    PRESERVED_RESIDENT_PROVIDERS,
    RETIRED_DEPRECATED_BRIDGES,
    RETIRED_PORTS,
    CallerMatch,
    RetirementReport,
    classify_repo_path,
    is_retired_plist,
    is_retired_provider,
)


def _mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in cast(dict[object, object], value).items()}


def _walk(value: object, path: str = "") -> Iterator[tuple[str, object]]:
    """Yield structural locations, including mapping keys, without scanning comments."""
    yield path, value
    if isinstance(value, dict):
        for key, child in _mapping(cast(object, value)).items():
            yield f"{path}.{key}#key", key
            yield from _walk(child, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(cast(list[object] | tuple[object, ...], value)):
            yield from _walk(child, f"{path}[{index}]")


def _retired_endpoint(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value in RETIRED_PORTS
    if isinstance(value, str):
        if value.isdecimal():
            return int(value) in RETIRED_PORTS
        return any(int(port) in RETIRED_PORTS
                   for port in cast(list[str], re.findall(r":(\d+)(?!\d)", value)))
    return False


def _resident_enabled(value: object) -> set[str]:
    """Recognize provider records, never incidental mentions in descriptions/routes."""
    found: set[str] = set()
    for path, node in _walk(value):
        record = _mapping(node)
        identity = record.get("provider_id", record.get("id"))
        if identity is None and path.rsplit(".", 1)[-1] in PRESERVED_RESIDENT_PROVIDERS:
            identity = path.rsplit(".", 1)[-1]
        if isinstance(identity, str) and identity in PRESERVED_RESIDENT_PROVIDERS:
            if record and record.get("enabled", True) is True:
                found.add(identity)
    return found


def scan_repo_retirement(repo_root: Path) -> RetirementReport:
    """Report retired live dependencies and missing resident/archival guarantees.

    Disabled retired manifests still count: their presence permits reactivation.
    Malformed or missing required inputs fail closed as actionable violations.
    JSON/YAML/plist locations use line 1 plus a structural path in the detail;
    topology diagnostics retain their exact AST line numbers.
    """
    active: list[CallerMatch] = []
    non_active: list[CallerMatch] = []

    def report(path: Path, detail: str, line: int = 1) -> None:
        rel = path.relative_to(repo_root).as_posix()
        match = CallerMatch(rel, line, classify_repo_path(rel), detail)
        (active if match.classification == "active_production" else non_active).append(match)

    for path in sorted((repo_root / "providers.d").glob("*.yaml")):
        try:
            manifest = cast(object, yaml.safe_load(path.read_text(encoding="utf-8")))
            record = _mapping(manifest)
            if not record:
                raise ValueError("expected a manifest mapping")
            provider = record.get("provider_id")
            if isinstance(provider, str) and is_retired_provider(provider):
                report(path, f"retired provider_id: {provider}")
            bridge = _mapping(_mapping(record.get("transport")).get("bridge"))
            endpoints = {"allow_base_url": record.get("allow_base_url"),
                         "transport.bridge.base_url": bridge.get("base_url")}
            for field, endpoint in endpoints.items():
                for location, item in _walk(endpoint, field):
                    if _retired_endpoint(item):
                        report(path, f"retired endpoint at {location}: {item}")
        except (OSError, ValueError, yaml.YAMLError) as exc:
            report(path, f"cannot inspect manifest: {exc}")

    preserved = True
    for filename in ("fleet.json", "catalog.lock.json"):
        path = repo_root / filename
        try:
            document = cast(object, json.loads(path.read_text(encoding="utf-8")))
            if not isinstance(document, dict):
                raise ValueError("expected a catalogue mapping")
            for location, item in _walk(cast(object, document)):
                if isinstance(item, str) and is_retired_provider(item):
                    report(path, f"retired provider reference at {location}: {item}")
            missing = PRESERVED_RESIDENT_PROVIDERS - _resident_enabled(cast(object, document))
            if missing:
                preserved = False
                report(path, f"resident providers absent or disabled: {', '.join(sorted(missing))}")
        except (OSError, ValueError) as exc:
            preserved = False
            report(path, f"cannot inspect catalogue: {exc}")

    for path in sorted((repo_root / "deploy/launchd").glob("*.plist")):
        if is_retired_plist(path.name):
            report(path, f"retired launchd plist: {path.name}")
        try:
            with path.open("rb") as stream:
                document = cast(object, plistlib.load(stream))
            if not isinstance(document, dict):
                raise ValueError("expected a plist mapping")
            environment = _mapping(_mapping(cast(object, document)).get("EnvironmentVariables"))
            for key, value in environment.items():
                if _retired_endpoint(value):
                    report(path, f"retired port in EnvironmentVariables.{key}: {value}")
        except (OSError, ValueError, plistlib.InvalidFileException) as exc:
            report(path, f"cannot inspect plist: {exc}")

    path = repo_root / "core/defaults.py"
    topology_names = {"BRIDGE_TELEMETRY_BACKEND_TOPOLOGY", "BRIDGE_TELEMETRY_TOPOLOGY"}
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        seen: set[str] = set()
        for statement in tree.body:
            if isinstance(statement, ast.AnnAssign):
                targets, expression = [statement.target], statement.value
            elif isinstance(statement, ast.Assign):
                targets, expression = statement.targets, statement.value
            else:
                continue
            names = {node.id for node in targets if isinstance(node, ast.Name)} & topology_names
            if not names or expression is None:
                continue
            seen.update(names)
            try:
                topology = cast(object, ast.literal_eval(expression))
            except (ValueError, TypeError):
                report(path, "cannot statically inspect topology", statement.lineno)
                continue
            for location, item in _walk(topology):
                if _retired_endpoint(item):
                    report(path, f"retired topology endpoint in {sorted(names)}{location}: {item}",
                           statement.lineno)
        if topology_names - seen:
            report(path, "missing topology definitions: " + ", ".join(sorted(topology_names - seen)))
    except (OSError, SyntaxError) as exc:
        report(path, f"cannot inspect topology: {exc}")

    for bridge in sorted(RETIRED_DEPRECATED_BRIDGES):
        marker = repo_root / bridge / "DEPRECATED.md"
        if marker.is_file():
            report(marker, "deprecated archive marker present")
        else:
            # Missing archival evidence is a production contract failure.
            active.append(CallerMatch(marker.relative_to(repo_root).as_posix(), 1,
                                      "active_production", "missing deprecated archive marker"))
    return RetirementReport(tuple(active), tuple(non_active), preserved, not active and preserved)
