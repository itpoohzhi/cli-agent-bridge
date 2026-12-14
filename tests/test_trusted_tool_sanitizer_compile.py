from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from adapters import ADAPTER_KINDS
from core.compile_model_records import backend_entry as pipeline_backend_entry
from core.fleet_compiler import backend_entry, compile_from_disk
from core.provider_manifest import load_manifests, read_yaml_file, validate_manifest

ROOT = Path(__file__).resolve().parents[1]
PROVIDERS_DIR = ROOT / "providers.d"
SCHEMA_PATH = PROVIDERS_DIR / "_schema" / "provider-manifest.schema.json"


def _load_agy_doc() -> dict[str, Any]:
    raw = read_yaml_file(PROVIDERS_DIR / "agy.yaml")
    assert isinstance(raw, dict)
    return cast(dict[str, Any], raw)


def test_schema_declares_trusted_tool_sanitizer_boolean_default_false() -> None:
    schema = cast(dict[str, Any], json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))
    properties = cast(dict[str, Any], schema["properties"])
    prop = cast(dict[str, Any], properties["trusted_tool_sanitizer"])
    assert prop["type"] == "boolean"
    assert prop["default"] is False


def test_provider_manifest_parses_true_and_omitted_as_false() -> None:
    doc = _load_agy_doc()
    doc["trusted_tool_sanitizer"] = True
    res = validate_manifest(doc, kinds=ADAPTER_KINDS, filename="agy.yaml")
    assert res.ok and res.manifest is not None
    assert res.manifest.trusted_tool_sanitizer is True

    doc.pop("trusted_tool_sanitizer", None)
    res_omitted = validate_manifest(doc, kinds=ADAPTER_KINDS, filename="agy.yaml")
    assert res_omitted.ok and res_omitted.manifest is not None
    assert res_omitted.manifest.trusted_tool_sanitizer is False


def test_provider_manifest_rejects_non_boolean_trusted_tool_sanitizer() -> None:
    for raw in ("true", 1, None):
        doc = _load_agy_doc()
        doc["trusted_tool_sanitizer"] = raw
        res = validate_manifest(doc, kinds=ADAPTER_KINDS, filename="agy.yaml")
        assert not res.ok
        assert "provider_manifest_invalid" in res.errors


def test_backend_entry_emits_trusted_tool_sanitizer_only_when_true() -> None:
    doc = _load_agy_doc()
    doc["trusted_tool_sanitizer"] = True
    res_true = validate_manifest(doc, kinds=ADAPTER_KINDS, filename="agy.yaml")
    assert res_true.ok and res_true.manifest is not None
    assert backend_entry(res_true.manifest)["trusted_tool_sanitizer"] is True
    assert pipeline_backend_entry(res_true.manifest)["trusted_tool_sanitizer"] is True

    doc["trusted_tool_sanitizer"] = False
    res_false = validate_manifest(doc, kinds=ADAPTER_KINDS, filename="agy.yaml")
    assert res_false.ok and res_false.manifest is not None
    assert "trusted_tool_sanitizer" not in backend_entry(res_false.manifest)
    assert "trusted_tool_sanitizer" not in pipeline_backend_entry(res_false.manifest)

    doc.pop("trusted_tool_sanitizer", None)
    res_none = validate_manifest(doc, kinds=ADAPTER_KINDS, filename="agy.yaml")
    assert res_none.ok and res_none.manifest is not None
    assert "trusted_tool_sanitizer" not in backend_entry(res_none.manifest)
    assert "trusted_tool_sanitizer" not in pipeline_backend_entry(res_none.manifest)


def test_only_agy_provider_compiles_with_trusted_tool_sanitizer() -> None:
    loaded = load_manifests(PROVIDERS_DIR, kinds=ADAPTER_KINDS)
    assert loaded.manifests
    compiled = compile_from_disk(providers_path=PROVIDERS_DIR, kinds=ADAPTER_KINDS).fleet
    backends = cast(dict[str, dict[str, Any]], compiled["backends"])
    assert backends["agy"].get("trusted_tool_sanitizer") is True
    for pid, entry in backends.items():
        if pid != "agy":
            assert "trusted_tool_sanitizer" not in entry, f"Unexpected trusted_tool_sanitizer on {pid}"


def test_backend_entry_ignores_truthy_non_bool_trusted_tool_sanitizer() -> None:
    doc = _load_agy_doc()
    doc["trusted_tool_sanitizer"] = False
    res = validate_manifest(doc, kinds=ADAPTER_KINDS, filename="agy.yaml")
    assert res.ok and res.manifest is not None
    base_manifest = res.manifest

    class _DuckManifest:
        def __init__(self, bad_value: Any) -> None:
            self.trusted_tool_sanitizer = bad_value

        def __getattr__(self, name: str) -> Any:
            return getattr(base_manifest, name)

    for value in ("yes", 1):
        duck: Any = _DuckManifest(value)
        assert "trusted_tool_sanitizer" not in pipeline_backend_entry(duck)
        assert "trusted_tool_sanitizer" not in backend_entry(duck)

