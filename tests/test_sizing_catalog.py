"""Проверки пропагации sizing-полей и output_budget_injection в fleet.json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from adapters import ADAPTER_KINDS
from core.compile_model_records import model_record
from core.provider_manifest import load_manifests, validate_manifest
from tools import fleet_compile

ROOT = Path(__file__).resolve().parents[1]


def _fleet_models_by_id() -> dict[str, dict[str, Any]]:
    raw = cast(dict[str, Any], json.loads((ROOT / "fleet.json").read_text(encoding="utf-8")))
    return {str(m["id"]): m for m in cast(list[dict[str, Any]], raw["models"])}


def test_codex_sizing_fields_in_fleet() -> None:
    models = _fleet_models_by_id()
    expected = {
        "gpt-6.1-sol": (500000, 340000, 64000, 9500),
        "gpt-6.2-sol": (500000, 340000, 64000, 9500),
        "gpt-6.1-terra": (500000, 340000, 128000, 9500),
        "gpt-6.3-astra": (272000, 200000, 128000, 9500),
    }
    for model_id, (ctx, safe_in, max_tok, bp) in expected.items():
        entry = models[model_id]
        assert entry["context_window"] == ctx
        assert entry["safe_input_tokens"] == safe_in
        assert entry["max_tokens"] == max_tok
        assert entry["effective_context_bp"] == bp
        assert entry.get("output_budget_injection") is not True


def test_deepseek_routes_distinct_and_marked_for_output_budget_injection() -> None:
    models = _fleet_models_by_id()
    flash = models["deepseek-v4.1-flash"]
    assert flash["backend"] == "openkodo"
    assert flash["max_tokens"] == 65536
    assert flash.get("output_budget_injection") is True

    routes = {str(r["backend"]): r for r in cast(list[dict[str, Any]], flash["routing"]["routes"])}
    assert routes["openkodo"]["max_tokens"] == 65536
    assert routes["opencode-go"]["max_tokens"] == 384000

    resident = models["opencode-go/deepseek-v4.1-flash"]
    assert resident["max_tokens"] == 384000
    assert resident.get("output_budget_injection") is True

    speed = models["deepseek-v4.1-flash-speed"]
    assert speed["backend"] == "opencode-go"
    assert speed["max_tokens"] == 384000
    assert speed.get("output_budget_injection") is True

    for model_id in (
        "deepseek-v4.1-flash-1214",
        "deepseek/deepseek-v4.1-flash-1214-uncensored",
        "deepseek-v4.1-flash-free",
    ):
        assert models[model_id].get("output_budget_injection") is True


def test_non_deepseek_models_do_not_set_output_budget_injection() -> None:
    models = _fleet_models_by_id()
    for mid in ("gpt-6.1-sol", "opencode-go/glm-5.3", "claude-haiku-5-5", "opencode-go/claude-haiku-5-5", "z-ai/glm-5.4"):
        assert models[mid].get("output_budget_injection") is not True

    loaded = load_manifests(ROOT / "providers.d", ADAPTER_KINDS)
    assert loaded.rejected_providers == {}
    by_pid = {m.provider_id: m for m in loaded.manifests}
    openkodo_haiku = by_pid["openkodo"].rule_for("claude-haiku-5-5")
    assert openkodo_haiku is not None and openkodo_haiku.fields.get("output_budget_injection") is not True
    opencode_go_ds = by_pid["opencode-go"].rule_for("deepseek-v4.1-flash")
    assert opencode_go_ds is not None and opencode_go_ds.fields.get("output_budget_injection") is True
    assert opencode_go_ds.fields.get("max_tokens") == 384000


def test_model_record_preserves_explicit_false_output_budget_injection() -> None:
    doc: dict[str, Any] = {
        "manifest_version": 1,
        "provider_id": "alpha",
        "kind": "passthrough",
        "owned_by": "alpha-bridge",
        "transport": {"bridge": {"base_url": "http://127.0.0.1:9100/v1"}},
        "limits": {"max_concurrent": 2, "quota_group": "alpha-quota"},
        "family_rule": {"type": "owned_by", "owned_by": "Alpha"},
        "models_overrides": {
            "alpha-one": {
                "efforts": ["high"],
                "default_effort": "high",
                "context_window": 100000,
                "safe_input_tokens": 80000,
                "effective_context_bp": 9500,
                "output_budget_injection": False,
            }
        },
    }
    validated = validate_manifest(doc, ADAPTER_KINDS, filename="alpha.yaml")
    assert validated.ok and validated.manifest is not None
    rec = model_record(validated.manifest, "alpha-one", {}, None)
    assert rec["safe_input_tokens"] == 80000
    assert rec["effective_context_bp"] == 9500
    assert rec["output_budget_injection"] is False


def test_fleet_compile_check_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    assert fleet_compile.main(["--check"]) == 0
