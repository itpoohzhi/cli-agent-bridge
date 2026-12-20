"""Контрактные тесты single-bridge реформы (W0-1, AD-002/004, OPEN-01/03/09)."""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

AUTH_MODULE = "core.hub_auth_keys"
CUTOVER_MODULE = "core.agy_cutover_state"

EXPECTED_CUTOVER_STAGES: tuple[str, ...] = (
    "PREPARE",
    "REPOINT_CLIENTS",
    "WARM_RESIDENT",
    "PARITY_GATE",
    "DRAIN_EXTERNAL",
    "MIGRATE_STATE",
    "VERIFY_STATE",
    "SWITCH",
    "SOAK",
    "RETIRE",
)

RATCHET_TEST_FILES: tuple[str, ...] = (
    "tests/docker_launcher/test_token_guard.py",
    "tests/docker_launcher/test_slot_publish_atomic.py",
    "tests/docker_launcher/test_ephemeral_cwd_and_seat.py",
)


def _require_module(name: str) -> ModuleType:
    """Импортировать целевой модуль или зафиксировать красный контрактный провал."""
    try:
        return importlib.import_module(name)
    except ImportError:
        pytest.fail(f"contract module not implemented yet: {name}")


def _build_select_call_args(
    sig: inspect.Signature,
    hub_cfg: Path,
    default_agy_cfg: Path,
) -> tuple[list[Any], dict[str, Any]]:
    """Подготовить аргументы вызова select_agy_config_path без allow_legacy_hub."""
    pos_args: list[Any] = []
    kwargs: dict[str, Any] = {}
    for name, param in sig.parameters.items():
        if name == "allow_legacy_hub" or param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        if name in ("env", "environ") and param.kind != inspect.Parameter.POSITIONAL_ONLY:
            kwargs[name] = dict(os.environ)
            continue
        if param.default is not inspect.Parameter.empty:
            continue
        lowered = name.lower()
        want_path = "Path" in str(param.annotation) and "str" not in str(param.annotation)
        if "env" in lowered:
            value: Any = dict(os.environ)
        elif "hub" in lowered or "legacy" in lowered:
            value = hub_cfg if want_path else str(hub_cfg)
        elif "agy" in lowered:
            value = None
        else:
            value = default_agy_cfg if want_path else str(default_agy_cfg)
        if param.kind == inspect.Parameter.POSITIONAL_ONLY:
            pos_args.append(value)
        else:
            kwargs[name] = value
    return pos_args, kwargs


def test_multi_key_auth_disabled_by_default() -> None:
    """Проверить, что мультиключевая авторизация выключена по умолчанию."""
    mod = _require_module(AUTH_MODULE)

    assert mod.MULTI_KEY_FLAG == "BRIDGE_HUB_MULTI_KEY_AUTH_ENABLED"
    assert mod.EXTRA_KEYS_ENV == "BRIDGE_HUB_EXTRA_AUTH_KEYS"
    assert mod.BASE_KEY_NAMES == ("BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY")
    assert mod.is_multi_key_auth_enabled({}) is False
    assert mod.extra_auth_key_names({}) == ()
    assert mod.auth_key_names({}) == mod.BASE_KEY_NAMES


def test_multi_key_auth_enabled() -> None:
    """Проверить нормализацию, дедуп и объединение ключей при включённом флаге."""
    mod = _require_module(AUTH_MODULE)

    env = {
        "BRIDGE_HUB_MULTI_KEY_AUTH_ENABLED": "1",
        "BRIDGE_HUB_EXTRA_AUTH_KEYS": "agy_bridge_key, BRIDGE_KEY",
    }
    assert mod.is_multi_key_auth_enabled(env) is True
    assert "AGY_BRIDGE_KEY" in mod.extra_auth_key_names(env)

    names = mod.auth_key_names(env)
    assert isinstance(names, tuple)
    assert names[: len(mod.BASE_KEY_NAMES)] == mod.BASE_KEY_NAMES
    assert names.count("AGY_BRIDGE_KEY") == 1
    assert names.count("BRIDGE_KEY") == 1
    assert names.count("DROID_DSH_BRIDGE_KEY") == 1
    assert len(names) == len(set(names))


def test_extra_keys_ignored_without_flag() -> None:
    """Проверить игнорирование EXTRA_KEYS при выключенном или отсутствующем флаге."""
    mod = _require_module(AUTH_MODULE)

    for flag_value in (None, "", "0", "false"):
        env: dict[str, str] = {mod.EXTRA_KEYS_ENV: "agy_bridge_key, extra_hub_key"}
        if flag_value is not None:
            env[mod.MULTI_KEY_FLAG] = flag_value
        assert mod.is_multi_key_auth_enabled(env) is False
        assert mod.auth_key_names(env) == mod.BASE_KEY_NAMES


def test_configsplit_no_silent_hub_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RATCHET-CONFIGSPLIT-001: без allow_legacy_hub конфиг хаба не подхватывается."""
    mod = importlib.import_module("core.agy_flag_config")
    select_fn = getattr(mod, "select_agy_config_path")
    sig = inspect.signature(select_fn)

    assert "allow_legacy_hub" in sig.parameters
    assert sig.parameters["allow_legacy_hub"].default is False

    hub_cfg = tmp_path / "legacy_hub_dynamic_config.json"
    hub_cfg.write_text("{}", encoding="utf-8")

    for key in list(os.environ):
        if "AGY" in key and ("CONFIG" in key or "FLAG" in key):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(hub_cfg))

    pos_args, kwargs = _build_select_call_args(
        sig,
        hub_cfg=hub_cfg,
        default_agy_cfg=tmp_path / "default_agy_config.json",
    )
    result = select_fn(*pos_args, **kwargs)
    if result is not None:
        raw_path = getattr(
            result,
            "path",
            result[0] if isinstance(result, tuple) and result else result,
        )
        if raw_path is not None:
            chosen = str(raw_path)
            assert hub_cfg.name not in chosen
            if chosen:
                assert Path(chosen).resolve() != hub_cfg.resolve()


def test_ratchet_test_bindings_exist() -> None:
    """Проверить наличие храповых тест-файлов OPEN-09 и тест-функций в них."""
    repo_root = Path(__file__).resolve().parent.parent

    for rel_path in RATCHET_TEST_FILES:
        test_file = repo_root / rel_path
        assert test_file.is_file(), f"missing ratchet test file: {rel_path}"
        content = test_file.read_text(encoding="utf-8")
        assert content.count("def test_") > 0, f"no test cases in {rel_path}"


def test_cutover_plan_order() -> None:
    """Проверить канонический порядок 10 стадий переключения и валидность плана."""
    mod = _require_module(CUTOVER_MODULE)

    expected_order = tuple(
        getattr(mod.CutoverStage, name) for name in EXPECTED_CUTOVER_STAGES
    )
    assert mod.CUTOVER_ORDER == expected_order
    assert len(mod.CUTOVER_ORDER) == 10
    assert mod.CUTOVER_ORDER.index(
        mod.CutoverStage.REPOINT_CLIENTS
    ) < mod.CUTOVER_ORDER.index(mod.CutoverStage.SWITCH)
    assert mod.CUTOVER_ORDER.index(
        mod.CutoverStage.DRAIN_EXTERNAL
    ) < mod.CUTOVER_ORDER.index(mod.CutoverStage.RETIRE)

    plan = mod.build_cutover_plan()
    assert isinstance(plan, list)
    assert len(plan) == 10
    assert tuple(step.stage for step in plan) == mod.CUTOVER_ORDER

    retire_step = next(
        step for step in plan if step.stage == mod.CutoverStage.RETIRE
    )
    assert "external_drained" in retire_step.preconditions
    assert "soak_complete" in retire_step.preconditions

    ok, errors = mod.plan_valid(plan)
    assert ok is True
    assert errors == []


def test_cutover_switch_requires_parity_gate() -> None:
    """Проверить обязательность parity_gate для шага SWITCH и отказ plan_valid."""
    mod = _require_module(CUTOVER_MODULE)

    plan = mod.build_cutover_plan()
    switch_step = next(
        step for step in plan if step.stage == mod.CutoverStage.SWITCH
    )
    assert switch_step.requires_parity_gate is True
    assert "parity_gate_pass" in switch_step.preconditions

    without_parity = [
        step for step in plan if step.stage != mod.CutoverStage.PARITY_GATE
    ]
    ok_missing, errors_missing = mod.plan_valid(without_parity)
    assert ok_missing is False
    assert errors_missing

    disabled_gate = [
        mod.CutoverStep(
            stage=step.stage,
            preconditions=step.preconditions,
            requires_parity_gate=False,
        )
        if step.stage == mod.CutoverStage.SWITCH
        else step
        for step in plan
    ]
    ok_disabled, errors_disabled = mod.plan_valid(disabled_gate)
    assert ok_disabled is False
    assert errors_disabled


def test_configsplit_env_limits() -> None:
    """Проверить env-управляемые TTL и лимит размера снимка dynamic-config."""
    mod = _require_module("core.agy_flag_config")

    assert mod.snapshot_read_limits({}) == (1.0, 65536)
    assert mod.snapshot_read_limits(
        {
            "AGY_FLAG_CACHE_TTL_S": "0.5",
            "AGY_DYNAMIC_CONFIG_MAX_BYTES": "1024",
        }
    ) == (0.5, 1024)
    assert mod.snapshot_read_limits(
        {
            "AGY_FLAG_CACHE_TTL_S": "abc",
            "AGY_DYNAMIC_CONFIG_MAX_BYTES": "-1",
        }
    ) == (1.0, 65536)


def test_configsplit_snapshot_size_cap(tmp_path: Path) -> None:
    """Проверить отклонение снимка конфига, превышающего env-лимит размера."""
    mod = _require_module("core.agy_flag_config")

    big = tmp_path / "big.json"
    big.write_text(
        '{"CAP_TEST_FLAG": true, "padding": "' + ("x" * 200) + '"}',
        encoding="utf-8",
    )
    assert big.stat().st_size > 100

    env_capped = {
        "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(big),
        "AGY_DYNAMIC_CONFIG_MAX_BYTES": "100",
    }
    assert (
        mod.read_agy_flag_bool(env_capped, "CAP_TEST_FLAG", False) is False
    )

    env_allowed = {
        "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(big),
        "AGY_DYNAMIC_CONFIG_MAX_BYTES": "100000",
    }
    assert (
        mod.read_agy_flag_bool(env_allowed, "CAP_TEST_FLAG", False) is True
    )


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
    """Гейт паритета в драйвере выкатки: полный хаб-coverage -> pass, без сбоев."""
    from deploy.rollout_driver import verify_single_bridge_parity

    reference_keys = (
        "SQLITE_REASONING_ENABLED",
        "AGY_ZERO_CANON_ENABLED",
        "lossless_delivery_enabled",
        "session_continuity_enabled",
        "AGY_MAX_TOOL_CALLS",
    )
    gate_pass, failures = verify_single_bridge_parity(reference_keys)
    assert gate_pass is True
    assert failures == ()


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
