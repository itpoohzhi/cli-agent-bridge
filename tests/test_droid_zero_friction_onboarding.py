from __future__ import annotations

# Zero-Friction онбординг Factory Droid: манифесты, приоритеты, алиасы, `fleet_compile --explain`.

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters import ADAPTER_KINDS  # noqa: E402
from core.backend_adapter import build_catalog  # noqa: E402
from core.fleet_compiler import compile_from_disk, load_header  # noqa: E402
from core.model_resolver import resolve_model  # noqa: E402
from core.provider_manifest import load_manifests  # noqa: E402
from tools import fleet_compile  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = ROOT / "providers.d"
NOW = "2026-11-07T00:00:00+03:00"
LMH = ["low", "medium", "high"]
DROID_MODELS = {  # model_id -> (вендор, default_effort, efforts)
    "gpt-6.1-sol": ("OpenAI", "high", LMH),
    "claude-sonnet-5-5": ("Anthropic", "high", [*LMH, "max"]),
    "gemini-3.8-flash": ("Google", "high", LMH),
    "gpt-6.1-sol-droid": ("OpenAI", "high", [*LMH, "max"]),
    "claude-sonnet-5-5-droid": ("Anthropic", "high", [*LMH, "max"]),
    "gemini-3.8-flash-droid": ("Google", "high", LMH),
}
PRIMARY = {
    "gpt-6.1-sol": "codex",
    "claude-sonnet-5-5": "claude-p",
    "gemini-3.8-flash": "droid",
    "gpt-6.1-sol-droid": "droid",
    "claude-sonnet-5-5-droid": "droid",
    "gemini-3.8-flash-droid": "droid",
    "claude-opus-5-5": "claude-p",
    "claude-haiku-5-5": "opencode-go-claude",
    "gemini-4-carbon": "agy",
    "gpt-6.1-terra": "codex",
}
ALTERNATES = {
    "gpt-6.1-sol": ["openai-key-2", "openai-key-3", "droid"],
    "gpt-6.1-terra": ["openai-key-2", "openai-key-3"],
    # В каталоге один backend claude-p (флагман) и agy; прежний bridge-http alias удалён.
    "claude-sonnet-5-5": ["agy", "droid"],
    "claude-haiku-5-5": ["claude-p", "openkodo"],
}
DIRECT_MODELS = (
    "deepseek-v4.1-flash",
)  # вне Droid: OpenKodo primary, далее OpenCode Go и NeuralWatt (резервные маршруты)
DIRECT_PRIMARY = {"deepseek-v4.1-flash": "openkodo"}
DIRECT_ALTERNATES = {
    "deepseek-v4.1-flash": [
        "neuralwatt",
        "opencode-go",
        "opencode-go-sub1",
        "opencode-go-sub2",
        "deepseek-direct",
    ],
}
SUFFIX_ALIASES = {
    **{
        f"gemini-3.8-flash-droid-{effort}": {
            "backend_id": "gemini-3.8-flash-droid",
            "backend": "droid",
            "effort": effort,
        }
        for effort in LMH
    },
    **{
        f"gpt-6.1-sol-droid-{effort}": {
            "backend_id": "gpt-6.1-sol-droid",
            "backend": "droid",
            "effort": effort,
        }
        for effort in (*LMH, "max")
    },
    **{
        f"claude-sonnet-5-5-droid-{effort}": {
            "backend_id": "claude-sonnet-5-5-droid",
            "backend": "droid",
            "effort": effort,
        }
        for effort in (*LMH, "max")
    },
    **{
        f"gpt-6.1-sol-{effort}": {
            "backend_id": "gpt-6.1-sol",
            "backend": "codex",
            "effort": effort,
        }
        for effort in (*LMH, "max")
    },
    **{
        f"gemini-4-hydrogen-{effort}": {
            "backend_id": "gemini-4-hydrogen",
            "backend": "agy",
            "effort": effort,
        }
        for effort in (*LMH, "xhigh")
    },
    **{
        f"gemini-4-argon-{effort}": {
            "backend_id": "gemini-4-argon",
            "backend": "agy",
            "effort": effort,
        }
        for effort in LMH
    },
    **{
        f"gemini-3.8-flash-{effort}": {
            "backend_id": "gemini-3.8-flash",
            "backend": "droid",
            "effort": effort,
        }
        for effort in LMH
    },
    **{
        f"gemini-3.8-flash-agy-{effort}": {
            "backend_id": "gemini-3.8-flash-agy",
            "backend": "agy",
            "effort": effort,
        }
        for effort in LMH
    },
    **{
        f"claude-sonnet-5-5-{effort}": {
            "backend_id": "claude-sonnet-5-5",
            "backend": "claude-p",
            "effort": effort,
        }
        for effort in (*LMH, "max")
    },
    **{
        f"claude-opus-5-5-{effort}": {
            "backend_id": "claude-opus-5-5",
            "backend": "claude-p",
            "effort": effort,
        }
        for effort in ("medium", "high")
    },
    "claude-haiku-5-5-low": {
        "backend_id": "claude-haiku-5-5",
        "backend": "claude-p",
        "effort": "low",
    },
}


@pytest.fixture(scope="module")
def compiled() -> Any:
    return compile_from_disk(kinds=ADAPTER_KINDS, now=NOW)


def _aliases() -> dict[str, Any]:
    return dict(load_header(PROVIDERS / "_fleet.yaml")["aliases"])


# ---- манифесты и тай-брейк ------------------------------------------------------------


def test_droid_manifest_registers_three_subscription_models() -> None:
    droid = next(
        m
        for m in load_manifests(PROVIDERS, ADAPTER_KINDS).manifests
        if m.provider_id == "droid"
    )
    assert (droid.enabled, droid.priority) == (False, 30)
    limits = droid.limits
    assert (limits.max_concurrent, limits.quota_group, limits.timeout_s) == (
        64,
        "factory-droid",
        450,
    )
    assert {r.model_id for r in droid.models_overrides} == set(DROID_MODELS)
    for rule in droid.models_overrides:
        vendor, default, efforts = DROID_MODELS[rule.model_id]
        assert rule.fields["efforts_pin"] == efforts  # ladder пробника ограничен
        assert rule.fields["efforts"] == efforts
        assert rule.fields["default_effort"] == default
        assert droid.family_rule.exact_map[rule.model_id] == vendor


def test_provider_priorities() -> None:
    manifests = load_manifests(PROVIDERS, ADAPTER_KINDS).manifests
    expected = {
        "droid": 30,
        "claude-p": 10,
        "agy": 10,
        "muse": 10,
        "codex": 10,
        "opencode-go": 10,
        "opencode-go-claude": 10,
        "opencode-zen": 50,
        "openai-key-2": 20,
        "openai-key-3": 20,
        "deepseek-direct": 20,
    }
    actual = {m.provider_id: m.priority for m in manifests}
    assert {key: actual[key] for key in expected} == expected


def test_primary_and_alternates_follow_priority(compiled: Any) -> None:
    backends = {m["id"]: m["backend"] for m in compiled.fleet["models"]}
    assert "gemini-3.8-flash-agy" not in backends
    assert "gemini-4-argon" not in backends
    for mid, provider in PRIMARY.items():
        assert compiled.sidecar["models"][mid]["provider"] == provider
        assert backends[mid] == provider
    for mid, alternates in ALTERNATES.items():
        assert [
            a["provider"] for a in compiled.sidecar["models"][mid]["alternates"]
        ] == alternates
    for mid in DIRECT_MODELS:
        assert compiled.sidecar["models"][mid]["provider"] == DIRECT_PRIMARY[mid]
        assert backends[mid] == DIRECT_PRIMARY[mid]
        assert compiled.sidecar["models"][mid]["alternates"] == [
            {"provider": provider} for provider in DIRECT_ALTERNATES[mid]
        ]
    assert compiled.sidecar["models"]["kimi-k3.1-pro"]["provider"] == "dashscope-intl"
    assert compiled.rejected == {} and compiled.rejected_providers == {}


def test_deepseek_flash_direct_primary_openkodo_and_alternates(compiled: Any) -> None:
    """DeepSeek вне Droid остаётся прямым ID: OpenKodo primary, затем резервы каталога."""
    backends = {m["id"]: m["backend"] for m in compiled.fleet["models"]}
    mid = "deepseek-v4.1-flash"
    assert compiled.sidecar["models"][mid]["provider"] == "openkodo"
    assert backends[mid] == "openkodo"
    assert compiled.sidecar["models"][mid]["alternates"] == [
        {"provider": provider} for provider in DIRECT_ALTERNATES[mid]
    ]
    droid = next(
        m
        for m in load_manifests(PROVIDERS, ADAPTER_KINDS).manifests
        if m.provider_id == "droid"
    )
    assert mid not in {r.model_id for r in droid.models_overrides}


def test_claude_p_efforts_are_extended(compiled: Any) -> None:
    by_id = {m["id"]: m for m in compiled.fleet["models"]}
    for mid, default in (("claude-opus-5-5", "high"), ("claude-haiku-5-5", "low")):
        expected = ["off", *LMH] if mid == "claude-haiku-5-5" else LMH
        assert by_id[mid]["efforts"] == expected
        assert by_id[mid]["default_effort"] == default


def test_fleet_json_is_in_sync(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    assert fleet_compile.main(["--check"]) == 0
    raw = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    droid = raw["backends"]["droid"]
    assert droid["enabled"] is False and droid["max_concurrent"] == 64
    # Версия/пин бинаря — из шапки манифеста, а не литерал теста (пере-снятие провенанса).
    header = load_header(PROVIDERS / "_fleet.yaml")
    assert raw["technical_ref"] == header["technical_ref"]


def test_explain_prints_deterministic_tiebreak(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    outputs: list[str] = []
    for _ in range(2):
        assert fleet_compile.main(["--explain", "gpt-6.1-sol"]) == 0
        outputs.append(capsys.readouterr().out)
    assert outputs[0] == outputs[1]
    doc = json.loads(outputs[0])
    assert (doc["model_id"], doc["primary"], doc["alternates"]) == (
        "gpt-6.1-sol",
        "codex",
        ["openai-key-2", "openai-key-3", "droid"],
    )
    assert [(c["priority"], c["provider_id"]) for c in doc["candidates"]] == [
        (10, "codex"),
        (20, "openai-key-2"),
        (20, "openai-key-3"),
        (30, "droid"),
    ]


def test_explain_unknown_model_fails(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path))
    assert fleet_compile.main(["--explain", "no-such-model"]) == 1
    assert capsys.readouterr().out == ""


# ---- алиасы ---------------------------------------------------------------------------


def test_suffix_aliases_match_pinned_ids_and_catalog(compiled: Any) -> None:
    aliases = _aliases()
    assert "deepseek-v4.1-flash" not in aliases
    # Pin the Droid aliases that are still published; unrelated providers may
    # extend the header independently. Removed aliases must stay absent.
    removed = {
        key
        for key in SUFFIX_ALIASES
        if key.startswith(("gemini-3.8-flash-", "gemini-4-argon-"))
        and "-droid-" not in key
    }
    for key, entry in SUFFIX_ALIASES.items():
        if key in removed:
            assert key not in aliases
        else:
            assert aliases[key] == entry
    by_id = {m["id"]: m for m in compiled.fleet["models"]}
    disabled_neuralwatt = {"neuralwatt", "neuralwatt-flex", "neuralwatt-speed"}
    for alias_id, entry in aliases.items():
        model = by_id[entry.get("backend_id", entry.get("target"))]
        if entry.get("backend") in disabled_neuralwatt:
            assert compiled.fleet["backends"][entry["backend"]]["enabled"] is False, alias_id
            continue
        if "backend" in entry:
            assert entry["backend"] in {
                model["backend"],
                *(r["backend"] for r in model.get("routing", {}).get("routes", [])),
            }
        assert entry.get("effort", entry.get("default_effort")) in model["efforts"]


@pytest.mark.parametrize(
    "alias",
    ["gpt-6.1-sol-high", "gemini-3.8-flash-droid-medium", "claude-haiku-5-5-low"],
)
def test_suffix_alias_resolves_to_base_with_effort(compiled: Any, alias: str) -> None:
    import copy

    fleet = copy.deepcopy(compiled.fleet)
    fleet["backends"]["droid"]["enabled"] = True
    models = build_catalog(fleet, ADAPTER_KINDS)["models"]
    entry = SUFFIX_ALIASES[alias]
    base = entry.get("backend_id", entry.get("target"))
    effort = entry.get("effort", entry.get("default_effort"))
    resolved = resolve_model(alias, models, _aliases())
    assert (resolved.base_id, resolved.effort) == (base, effort)


def test_deepseek_flash_is_not_redirected_to_free(compiled: Any) -> None:
    models = build_catalog(compiled.fleet, ADAPTER_KINDS)["models"]
    assert models["deepseek-v4.1-flash"]["backend"] == "openkodo"  # не droid и не free
    assert "deepseek-v4.1-flash" not in _aliases()
    assert (
        "deepseek-v4.1-flash-free" in models
    )  # явный бесплатный ID остаётся доступным
