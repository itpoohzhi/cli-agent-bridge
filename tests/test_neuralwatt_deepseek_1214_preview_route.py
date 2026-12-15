"""Preview-маршрут NeuralWatt для deepseek-v4.1-flash -> deepseek-v4.1-flash-1214."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_neuralwatt_standard_overrides_upstream_to_1214() -> None:
    data = yaml.safe_load((ROOT / "providers.d" / "neuralwatt.yaml").read_text(encoding="utf-8"))
    override = data["models_overrides"]["deepseek-v4.1-flash"]
    assert override["upstream_model"] == "deepseek-v4.1-flash-1214"


def test_fleet_neuralwatt_route_carries_1214_upstream() -> None:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    models_by_id = {m["id"]: m for m in fleet["models"]}
    entry = models_by_id["deepseek-v4.1-flash"]
    routes = {r["route_id"]: r for r in entry["routing"]["routes"]}
    assert routes["neuralwatt"]["upstream_model"] == "deepseek-v4.1-flash-1214"
    # Резервный маршрут сохраняет собственное имя модели для своего шлюза.
    assert "upstream_model" not in routes["opencode-go"]
