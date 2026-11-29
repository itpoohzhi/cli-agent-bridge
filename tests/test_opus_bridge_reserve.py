import json
from pathlib import Path
from typing import Any, Mapping

import yaml


ROOT = Path(__file__).resolve().parents[1]
EXPECTED_MODELS = (
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
)


def _fleet() -> dict[str, Any]:
    return json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))


def _fleet_routes(fleet: Mapping[str, Any]) -> list[dict[str, Any]]:
    return next(
        m for m in fleet["models"] if m["id"] == "claude-opus-5-5"
    )["routing"]["routes"]


def test_provider_static_models() -> None:
    config = yaml.safe_load(
        (ROOT / "providers.d/claude-p-bridge-http.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert set(EXPECTED_MODELS).issubset(config["discovery"]["static"])


def test_fleet_has_ordered_opus_reserve() -> None:
    routes = _fleet_routes(_fleet())
    by_backend = {r["backend"]: r for r in routes}
    assert by_backend["claude-p-bridge-http"] == {
        "route_id": "claude-p-bridge-http",
        "backend": "claude-p-bridge-http",
        "weight": 0,
        "priority": 15,
    }
    assert (
        by_backend["claude-p"]["priority"]
        < by_backend["claude-p-bridge-http"]["priority"]
        < by_backend["agy"]["priority"]
    )


def test_compiler_preserves_opus_reserve() -> None:
    from core.fleet_compiler import compile_fleet

    assert _fleet_routes(compile_fleet()) == _fleet_routes(_fleet())
