"""Wave W22: retired image transport must not imply confirmed resident support."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from core.retirement_contract import CLAUDE_IMAGE_FALLBACK_MODELS

REPO_ROOT = Path(__file__).resolve().parents[1]
RETIRED_PROVIDER = "claude-p-bridge-http"


@pytest.fixture()
def fleet() -> dict[str, object]:
    return json.loads((REPO_ROOT / "fleet.json").read_text(encoding="utf-8"))


def _models(document: dict[str, object]) -> dict[str, dict[str, object]]:
    models = document["models"]
    assert isinstance(models, list)
    return {str(model["id"]): model for model in models}


@pytest.mark.parametrize("model_id", CLAUDE_IMAGE_FALLBACK_MODELS)
def test_claude_model_images_confirmed_without_retired_route(
    fleet: dict[str, object], model_id: str
) -> None:
    model = _models(fleet)[model_id]
    if model_id == "claude-haiku-5-5":
        backend, image_status, resident_weight = "opencode-go-claude", "confirmed", 0
    else:
        backend, image_status, resident_weight = "claude-p", "confirmed", 100
    assert model["backend"] == backend

    images = model["images"]
    assert isinstance(images, dict)
    assert images["status"] == image_status
    if backend == "claude-p":
        assert images["method"] == "claude-inline-image"

    routing = model["routing"]
    assert isinstance(routing, dict)
    routes = routing["routes"]
    assert isinstance(routes, list)
    retired = [route for route in routes if route.get("route_id") == RETIRED_PROVIDER]
    assert retired == []

    resident = [route for route in routes if route.get("route_id") == "claude-p"]
    assert len(resident) == 1
    assert resident[0]["weight"] == resident_weight
    assert resident[0]["backend"] == "claude-p"


def test_muse_resident_backend_and_model_routes_remain_active(
    fleet: dict[str, object],
) -> None:
    backends = fleet["backends"]
    assert isinstance(backends, dict)
    muse = backends["muse"]
    assert isinstance(muse, dict)
    assert muse["enabled"] is True
    assert muse["kind"] == "stdio_resident"

    muse_models = [
        model
        for model in _models(fleet).values()
        if model["backend"] == "muse"
    ]
    assert muse_models
    routed_muse_models = []
    for model in muse_models:
        routing = model.get("routing", {})
        assert isinstance(routing, dict)
        routes = routing.get("routes", [])
        assert routes == [] or any(
            route.get("backend") == "muse" and route.get("weight") == 100
            for route in routes
        )
        if routes:
            routed_muse_models.append(model)
    assert routed_muse_models


def test_fleet_compile_check_exits_zero() -> None:
    completed = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools/fleet_compile.py"), "--check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
