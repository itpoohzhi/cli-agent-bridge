"""Регрессия: в stdlib-рантайме без PyYAML адаптер читает allow_base_url из JSON-сайдкара."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import adapters.gigachat_gopro_adapter as gopro_adapter_mod
from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from core.gopro_limits import load_gopro_limits

_HOST = "https://gigachat.sberdevices.ru"


def _catalog() -> dict[str, object]:
    return {"backends": {"gigachat-corp": {"kind": "gigachat_gopro", "base_url": _HOST}}, "models": []}


def test_adapter_reads_allowlist_from_sidecar_when_yaml_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """При пустом load_manifests (нет PyYAML) адаптер берёт allow_base_url из catalog.lock.json."""
    defaults_path = Path(gopro_adapter_mod.__file__).with_name("gigachat_gopro_defaults.json")
    defaults = json.loads(defaults_path.read_text(encoding="utf-8"))
    limits = load_gopro_limits({**defaults, "safety_cap_s": 1800.0})
    sidecar = tmp_path / "catalog.lock.json"
    sidecar.write_text(
        json.dumps(
            {
                "providers": {
                    "gigachat-corp": {
                        "allow_base_url": [
                            {"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443, "path_prefix": "/"}
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_CATALOG_LOCK", str(sidecar))
    monkeypatch.setattr(gopro_adapter_mod, "load_manifests", lambda **_kw: SimpleNamespace(manifests=[]))
    cfg: dict[str, object] = {
        "base_url": _HOST,
        "idle_timeout_s": limits.token_timeout_s,
        "safety_cap_s": limits.safety_cap_s,
        "max_concurrent": 4,
    }
    adapter = GigaChatGoProAdapter("gigachat-corp", cfg, _catalog)
    assert adapter.kind == "gigachat_gopro"
    with pytest.raises(ValueError, match="gopro_origin_denied"):
        _ = GigaChatGoProAdapter("gigachat-corp", {**cfg, "base_url": "https://evil.example.com"}, _catalog)
    with pytest.raises(ValueError, match="gopro_manifest_unavailable"):
        _ = GigaChatGoProAdapter("missing-in-sidecar", cfg, _catalog)
