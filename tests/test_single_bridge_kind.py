"""Контракты native kind agy, роутинга, deploy и гейтов single-bridge (W2/W3)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

def test_manifest_kind_agy_registered() -> None:
    """First-class kind: agy обязан быть зарегистрирован в ADAPTER_KINDS (AD-006)."""
    import adapters
    from adapters.agy_adapter import AgyBackendAdapter

    assert adapters.ADAPTER_KINDS["agy"] is AgyBackendAdapter


def test_manifest_kind_agy_native_constraints() -> None:
    """Нативный kind agy: без base_url/api_key_env (CLI-транспорт, fail-closed)."""
    from core.backend_adapter import KindConstraints, kind_constraints
    from adapters import ADAPTER_KINDS

    constraints = kind_constraints(ADAPTER_KINDS, "agy")
    assert isinstance(constraints, KindConstraints)
    assert constraints.base_url_allowed is False
    assert constraints.api_key_env_allowed is False
    assert constraints.pin_required is False


def _hub_server_module() -> ModuleType:
    """Корневой server.py хаба; устойчив к затенению bridges/agy-bridge/server.py."""
    cached = sys.modules.get("server")
    root_path = Path(__file__).resolve().parents[1] / "server.py"
    if cached is not None and Path(str(cached.__file__)).resolve() == root_path.resolve():
        return cached
    spec = importlib.util.spec_from_file_location("hub_server_for_contracts", root_path)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    sys.modules["hub_server_for_contracts"] = loaded
    spec.loader.exec_module(loaded)
    return loaded


def test_routing_token_cache_multi_key_enabled(tmp_path: Path) -> None:
    """Multi-key auth: включённый флаг добавляет extra-ключи к валидации TokenCache."""
    TokenCache = _hub_server_module().TokenCache

    env = {
        "BRIDGE_HUB_MULTI_KEY_AUTH_ENABLED": "1",
        "BRIDGE_HUB_EXTRA_AUTH_KEYS": "agy_bridge_key",
        "BRIDGE_KEY": "hub-test-key-alpha",
        "DROID_DSH_BRIDGE_KEY": "droid-test-key-beta",
        "AGY_BRIDGE_KEY": "agy-test-key-gamma",
    }
    cache = TokenCache(path=tmp_path / "absent.env", environ=env)
    assert cache.is_valid("hub-test-key-alpha")
    assert cache.is_valid("droid-test-key-beta")
    assert cache.is_valid("agy-test-key-gamma")
    assert not cache.is_valid("wrong-key")


def test_routing_token_cache_extra_keys_off_by_default(tmp_path: Path) -> None:
    """Без флага multi-key extra-имена не участвуют (fail-closed, default false)."""
    TokenCache = _hub_server_module().TokenCache

    env = {
        "BRIDGE_HUB_EXTRA_AUTH_KEYS": "agy_bridge_key",
        "BRIDGE_KEY": "hub-test-key-alpha",
        "AGY_BRIDGE_KEY": "agy-test-key-gamma",
    }
    cache = TokenCache(path=tmp_path / "absent.env", environ=env)
    assert cache.is_valid("hub-test-key-alpha")
    assert not cache.is_valid("agy-test-key-gamma")


def test_deploy_hub_plist_renders_agy_split(tmp_path: Path) -> None:
    """Hub-поколение несёт РАЗДЕЛЬНЫЕ пути конфигов: hub dynamic_config.json и AGY agy_dynamic_config.json."""
    from deploy.phase1_preparation import prepare_phase1

    result = prepare_phase1(sandbox_root=tmp_path, apply=False)
    hub_blue = next(
        f for f in result.planned_files
        if f.profile == "hub" and f.kind == "plist" and "blue" in str(f.target)
    )
    text = hub_blue.content.decode("utf-8")
    assert "AGY_BRIDGE_DYNAMIC_CONFIG_PATH" in text
    assert "agy_dynamic_config.json" in text
    assert "dynamic/dynamic_config.json" in text


def test_deploy_agy_profile_deprecated() -> None:
    """Профиль agy — deprecated на rollback-окно переходного периода; hub активен."""
    from deploy.rollout_model import AGY_PROFILE, HUB_PROFILE

    assert AGY_PROFILE.deprecated is True
    assert HUB_PROFILE.deprecated is False


def test_drain_single_bridge_parity_gate() -> None:
    """Fail-closed гейт: verified-ключи учитываются, неподключённые фичи держат гейт красным."""
    from deploy.rollout_driver import verify_single_bridge_parity

    verified_keys = (
        "AGY_ZERO_CANON_ENABLED",
        "lossless_delivery_enabled",
        "AGY_MAX_TOOL_CALLS",
        "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED",
    )

    gate_pass, failures = verify_single_bridge_parity(verified_keys)
    assert gate_pass is False
    assert "ban_dash_p" in failures
    assert "session_continuity" in failures
    assert failures  # гейт честно красный до подключения всех протокольных контрактов

    invalid_key = "BRIDGE_AGY_STANDBY_ENABLED"
    gate_pass, failures = verify_single_bridge_parity((invalid_key,))
    assert gate_pass is False
    assert invalid_key in failures
    assert verify_single_bridge_parity(()) == (False, ("reference_keys_required",))


def test_drain_retire_requires_parity_guard() -> None:
    """Retire-guard: без parity_gate_pass снятие :9887 запрещено (односторонняя AD-001/AD-007)."""
    from deploy.rollout_driver import SINGLE_BRIDGE_RETIRE_GUARD

    assert SINGLE_BRIDGE_RETIRE_GUARD == "parity_gate_pass"


def test_manifest_agy_provider_native_kind() -> None:
    """Провайдер agy: нативный kind (route=cli/resident внутри хаба, без внешнего :9887)."""
    from adapters import ADAPTER_KINDS
    from core.provider_manifest import manifest_files, read_yaml_file, validate_manifest

    root = Path(__file__).resolve().parents[1]
    docs = {path.stem: read_yaml_file(path) for path in manifest_files(root / "providers.d")}
    result = validate_manifest(docs["agy"], ADAPTER_KINDS, env={})
    assert result.ok and result.manifest is not None
    manifest = result.manifest
    assert manifest.kind == "agy"
    assert manifest.transport.bridge is None
    assert manifest.transport.direct is not None
    argv_lists = (manifest.transport.direct.cli.argv_by_executable or {}).values()
    assert all(arg != "-p" for argv in argv_lists for arg in argv)
    assert manifest.transport.direct.cli.prompt_via == "stdin"


def test_cutover_plan_order_errors() -> None:
    """Точные диагностики plan_valid: пропущенная/дублированная/переставленная стадия."""
    from tests.test_single_bridge_contracts import CUTOVER_MODULE, _require_module

    mod = _require_module(CUTOVER_MODULE)
    plan = mod.build_cutover_plan()

    missing = [s for s in plan if s.stage != mod.CutoverStage.PARITY_GATE]
    ok_m, errors_m = mod.plan_valid(missing)
    assert ok_m is False and len(errors_m) == 1 and "отсутствуют стадии" in errors_m[0], errors_m

    dup = [*plan, plan[-1]]
    ok_d, errors_d = mod.plan_valid(dup)
    assert ok_d is False and any("дублируются стадии" in e for e in errors_d), errors_d

    swapped = list(plan)
    i = mod.CUTOVER_ORDER.index(mod.CutoverStage.WARM_RESIDENT)
    swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
    ok_o, errors_o = mod.plan_valid(swapped)
    assert ok_o is False and any("канонический порядок" in e for e in errors_o), errors_o
