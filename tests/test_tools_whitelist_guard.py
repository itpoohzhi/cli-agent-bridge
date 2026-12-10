"""Регрессии: адаптивные списки параметров не разрешают удалять инструменты."""

# pyright: strict

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest
import yaml

from adapters import ADAPTER_KINDS
from core.backend_params import BACKEND_PARAMS_INVALID, validate_backend_params
from core.provider_manifest import load_manifests

ROOT = Path(__file__).resolve().parent.parent


def _mapping(value: object) -> Mapping[str, object]:
    assert isinstance(value, dict)
    return cast(Mapping[str, object], value)


def _assert_excludes_tooling(document: object, source: str) -> None:
    params = _mapping(_mapping(document).get("params", {}))
    whitelist = params.get("adaptive_whitelist", [])
    assert isinstance(whitelist, list), source
    assert not {"tools", "tool_choice"}.intersection(cast(list[str], whitelist)), source


def test_fleet_adaptive_whitelists_exclude_tooling() -> None:
    fleet = _mapping(cast(object, json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))))
    for backend_id, backend in _mapping(fleet["backends"]).items():
        _assert_excludes_tooling(backend, backend_id)


def test_manifest_adaptive_whitelists_exclude_tooling() -> None:
    paths = sorted((ROOT / "providers.d").glob("*.yaml"))
    assert paths
    for path in paths:
        document = cast(object, yaml.safe_load(path.read_text(encoding="utf-8")))
        _assert_excludes_tooling(document, path.name)
    for manifest in load_manifests(None, ADAPTER_KINDS).manifests:
        assert not {"tools", "tool_choice"}.intersection(manifest.params.adaptive_whitelist), manifest.provider_id


@pytest.mark.parametrize("param", ["tools", "tool_choice"])
def test_validate_rejects_adaptive_tooling_drop(param: str) -> None:
    assert validate_backend_params({"adaptive_whitelist": [param]}) == BACKEND_PARAMS_INVALID
