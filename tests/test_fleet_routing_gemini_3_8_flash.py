"""Flash follows the droid-off runtime contract; retired AGY IDs stay absent."""
from __future__ import annotations
import json
from pathlib import Path
import pytest
from core.catalog_flags import apply_droid_catalog_gate
from core.passthrough_autonomy import resolve_target_model
ROOT = Path(__file__).resolve().parents[1]
EFFORTS = ("low", "medium", "high")

def _fleet():
    raw = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    return apply_droid_catalog_gate(raw, enabled=False)

def test_base_model_routes_to_agy_with_upstream():
    model = next(m for m in _fleet()["models"] if m["id"] == "gemini-3.8-flash")
    assert model["backend"] == "agy"
    assert resolve_target_model(model, "gemini-3.8-flash") == "gemini-3.8-flash"

@pytest.mark.parametrize("effort", EFFORTS)
def test_legacy_aliases_stay_absent_and_droid_aliases_keep_owner(effort):
    # droid_off changes only the base route; it does not invent legacy aliases.
    aliases = _fleet()["aliases"]
    assert f"gemini-3.8-flash-{effort}" not in aliases
    assert aliases[f"gemini-3.8-flash-droid-{effort}"] == {
        "backend_id": "gemini-3.8-flash-droid", "backend": "droid", "effort": effort}

def test_explicit_agy_slot_is_retired():
    fleet = _fleet()
    assert "gemini-3.8-flash-agy" not in {m["id"] for m in fleet["models"]}
    assert not any(a.startswith("gemini-3.8-flash-agy") for a in fleet["aliases"])

def test_catalog_lock_primary_providers():
    models = json.loads((ROOT / "catalog.lock.json").read_text(encoding="utf-8"))["models"]
    # The compiled catalog records the raw owner; runtime applies droid_off.
    assert models["gemini-3.8-flash"]["provider"] == "droid"
    assert "gemini-3.8-flash-agy" not in models
