"""Direct-only CLI-провайдер в compile-пайплайне (single-bridge, kind: agy)."""

from __future__ import annotations

from typing import Any

from tests.test_fleet_compiler import compile_docs, manifest_doc


def _direct_cli() -> Any:
    return manifest_doc(
        "gamma",
        kind="agy",
        owned_by="hub",
        transport={
            "direct": {
                "type": "cli",
                "cli": {
                    "executables": ["~/.local/bin/agy.real"],
                    "argv_by_executable": {"~/.local/bin/agy.real": ["--model", "{slot}"]},
                    "prompt_via": "stdin",
                    "output": {"format": "text"},
                },
            }
        },
        family_rule={"type": "prefix", "prefix": {"verified": True, "map": {"gamma-": "Google"}}},
        limits={"max_concurrent": 4, "quota_group": "gamma-quota", "timeout_s": 600},
    )


def test_direct_only_cli_provider_compiled_into_fleet() -> None:
    result = compile_docs(manifest_doc(), _direct_cli())
    assert "gamma" in result.fleet["backends"]
    gamma_entry = result.fleet["backends"]["gamma"]
    assert gamma_entry["kind"] == "agy" and "base_url" not in gamma_entry
    assert "api_key_env" not in gamma_entry
    assert {m["id"] for m in result.fleet["models"] if m["backend"] == "gamma"} == {"gamma-one", "gamma-two"}
    assert result.sidecar["models"]["gamma-one"]["provider"] == "gamma"
    assert result.sidecar["models"]["gamma-one"]["in_fleet"] is True
    assert result.sidecar["providers"]["gamma"]["bridge"] is False
    assert result.sidecar["providers"]["gamma"]["direct"]["type"] == "cli"


def test_passthrough_kind_without_bridge_still_rejected() -> None:
    """Fail-closed: passthrough-провайдер без bridge остаётся отклонённым (base_url обязателен)."""
    direct_http = manifest_doc(
        "gamma",
        transport={"direct": {"type": "http", "http": {"base_url": "http://127.0.0.1:10830/go/v1", "path": "/x"}}},
        allow_base_url=[{"scheme": "http", "host": "127.0.0.1", "port": 10830, "path_prefix": "/go"}],
    )
    result = compile_docs(manifest_doc(), direct_http)
    assert result.rejected_providers == {"gamma": ("backend_base_url_missing",)}
    assert "gamma" not in result.fleet["backends"]
    assert all(m["backend"] != "gamma" for m in result.fleet["models"])
