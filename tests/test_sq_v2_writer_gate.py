"""Тесты runtime-гейта B-10 (core.quarantine_v2_writer_gate)."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import TypeVar

import pytest

from core import quarantine_v2_writer_gate as gate
from core.quarantine_v2_writer_gate import CacheBinding, GateLayer, SqSwitch
from core.sq_config_adapter import SlidingQuarantineConfigAdapter

T = TypeVar("T")
PRIMARY = "BRIDGE_SLIDING_QUARANTINE_ENABLED"
ALIAS = "BRIDGE_SQ_ENABLED"
SQ_PATHS = {
    "BRIDGE_QUOTA_CACHE_PATH": "/tmp/sq-gate/quota.json",
    "BRIDGE_SQ_CHECKPOINT_PATH": "/tmp/sq-gate/checkpoint.json",
}

def _bounded(call: Callable[[], T]) -> T:
    results: list[T] = []
    worker = threading.Thread(target=lambda: results.append(call()), daemon=True)
    worker.start()
    worker.join(5.0)
    assert results, "вызов завис или завершился исключением"
    return results[0]

def _config_env(path: Path) -> dict[str, str]:
    return {"BRIDGE_DYNAMIC_CONFIG_PATH": str(path)}

def _bundle(root: Path) -> Path:
    root.mkdir()
    (root / "health.v2.json").write_text("{}", encoding="utf-8")
    return root / "cooldowns.v2.json"

@pytest.mark.parametrize(
    ("env", "switch", "reason", "layer"),
    [
        ({}, SqSwitch.OFF, "", GateLayer.NONE),
        (SQ_PATHS, SqSwitch.OFF, "", GateLayer.NONE),
        ({**SQ_PATHS, "BRIDGE_QUARANTINE_V2_ENABLED": "true"}, SqSwitch.OFF, "env_binding", GateLayer.ENV),
        ({PRIMARY: "false", ALIAS: "true"}, SqSwitch.OFF, "", GateLayer.NONE),
        ({PRIMARY: "true", ALIAS: "false"}, SqSwitch.OFF, "sq_switch", GateLayer.ENV),
        ({ALIAS: " ON "}, SqSwitch.OFF, "sq_switch", GateLayer.ENV),
        ({PRIMARY: "maybe"}, SqSwitch.OFF, "config_unreadable", GateLayer.ENV),
        ({PRIMARY: ""}, SqSwitch.OFF, "config_unreadable", GateLayer.ENV),
        ({}, SqSwitch.ON, "sq_switch", GateLayer.DYNAMIC_CONFIG),
        ({}, SqSwitch.UNREADABLE, "config_unreadable", GateLayer.DYNAMIC_CONFIG),
        ({PRIMARY: "0"}, SqSwitch.ON, "sq_switch", GateLayer.DYNAMIC_CONFIG),
    ],
)
def test_prelock_table(env: Mapping[str, str], switch: SqSwitch, reason: str, layer: GateLayer) -> None:
    """Таблица решений до блокировки."""
    decision = gate.evaluate_prelock_gate(env, switch)
    assert (decision.reason, decision.layer) == (reason, layer)
    assert decision.allowed is (reason == "")
    assert decision.code == (gate.B10_CODE if reason else "")

def test_refuse_process_env_on_without_json(tmp_path: Path) -> None:
    """Env=ON запрещает писателя и без dynamic_config.json."""
    env = _config_env(tmp_path / "absent.json")
    gate.refuse_bound_process(env)
    with pytest.raises(gate.SqStoreBoundError) as caught:
        gate.refuse_bound_process({**env, ALIAS: "true"})
    assert (caught.value.code, caught.value.reason) == (gate.B10_CODE, "sq_switch")
    assert caught.value.layer is GateLayer.ENV
    assert str(caught.value) == f"{gate.B10_CODE}: sq_switch (layer=env)"

def test_dynamic_config_path_default_and_override(tmp_path: Path) -> None:
    """Путь берётся из env, иначе из домашнего каталога."""
    assert gate.dynamic_config_path(_config_env(tmp_path)) == tmp_path
    default = Path(os.path.expanduser("~/.config/cli-agent-bridge/dynamic_config.json"))
    assert gate.dynamic_config_path({}) == default

@pytest.mark.parametrize(
    "content",
    [
        b"{broken",
        b"",
        b"[]",
        b"\xff",
        b'{"enabled": "true"}',
        b'{"enabled": 1}',
        b'{"enabled": null}',
        b'{"BRIDGE_SQ_ENABLED": "false", "enabled": false}',
        b'{"sliding_quarantine": []}',
        b'{"sliding_quarantine": null}',
        b'{"sliding_quarantine": {"enabled": 0}}',
        b"[" * 60000,
        b'{"enabled": false}'.ljust(gate.MAX_DYNAMIC_CONFIG_BYTES + 1),
    ],
    ids=lambda content: repr(content[:40]),
)
def test_dynamic_switch_bad_content(tmp_path: Path, content: bytes) -> None:
    """Некорректное содержимое даёт UNREADABLE."""
    path = tmp_path / "dynamic.json"
    path.write_bytes(content)
    assert gate.read_dynamic_switch(_config_env(path)) is SqSwitch.UNREADABLE

def test_dynamic_switch_missing_and_exact_limit(tmp_path: Path) -> None:
    """Нет файла — OFF; ровно 65536 байт ещё читаются."""
    path = tmp_path / "dynamic.json"
    assert gate.MAX_DYNAMIC_CONFIG_BYTES == 65536
    assert gate.read_dynamic_switch(_config_env(path)) is SqSwitch.OFF
    path.write_bytes(b'{"enabled": true}'.ljust(65536))
    assert gate.read_dynamic_switch(_config_env(path)) is SqSwitch.ON

def test_dynamic_switch_special_files(tmp_path: Path) -> None:
    """FIFO, симлинк (в том числе битый) и каталог дают UNREADABLE без зависания."""
    fifo, link, dangling = tmp_path / "fifo", tmp_path / "link", tmp_path / "dangling"
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    os.mkfifo(fifo)
    link.symlink_to(target)
    dangling.symlink_to(tmp_path / "absent")
    for path in (fifo, link, dangling, tmp_path):
        env = _config_env(path)
        assert _bounded(lambda env=env: gate.read_dynamic_switch(env)) is SqSwitch.UNREADABLE

@pytest.mark.skipif(os.geteuid() == 0, reason="root игнорирует права доступа")
def test_dynamic_switch_permission_denied(tmp_path: Path) -> None:
    """EACCES даёт UNREADABLE."""
    path = tmp_path / "dynamic.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0)
    try:
        assert gate.read_dynamic_switch(_config_env(path)) is SqSwitch.UNREADABLE
    finally:
        path.chmod(0o600)

@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, False),
        ({PRIMARY: True, ALIAS: False, "enabled": False}, True),
        ({PRIMARY: False, ALIAS: True, "enabled": True}, False),
        ({ALIAS: True, "enabled": False}, True),
        ({ALIAS: False, "enabled": True}, False),
        ({"enabled": True, "sliding_quarantine": {"enabled": False}}, True),
        ({"enabled": False, "sliding_quarantine": {"enabled": True}}, False),
        ({"sliding_quarantine": {"enabled": True}}, True),
        ({"sliding_quarantine": {}}, False),
    ],
)
def test_dynamic_switch_adapter_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, object], expected: bool
) -> None:
    """Приоритет JSON-ключей совпадает с SlidingQuarantineConfigAdapter."""
    path = tmp_path / "dynamic.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.delenv(PRIMARY, raising=False)
    monkeypatch.delenv(ALIAS, raising=False)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    assert gate.read_dynamic_switch(_config_env(path)) is (SqSwitch.ON if expected else SqSwitch.OFF)
    assert SlidingQuarantineConfigAdapter(0).current().enabled is expected

@pytest.mark.parametrize(
    ("data", "reason"),
    [
        ({}, ""),
        ({"_tombstones": {}}, ""),
        ({"_sq_overlays": {}}, ""),
        ({"mirror_version": 3}, ""),
        ({"route": {"until": 1, "reason": "quota", "mirror_version": 3}}, ""),
        ({"mirror_boot_id": "boot"}, "store_marks"),
        ({"mirror_epoch": 0}, "store_marks"),
        ({"_sq_overlays": {"route": {}}}, "store_marks"),
        ({"_tombstones": {"route": 1}}, "store_marks"),
        ({"_tombstones": []}, "store_unreadable"),
        ({"_sq_overlays": None}, "store_unreadable"),
        ({"expired": {"until": 1, "reason": "sliding_quarantine"}}, "store_marks"),
        ({"ok": {"until": 9}, "foreign": {"mirror_epoch": 0}}, "store_marks"),
        ({"foreign": {"mirror_boot_id": None}}, "store_marks"),
    ],
)
def test_inlock_markers(data: dict[str, object], reason: str) -> None:
    """Дисковые метки SQ блокируют запись, собственные поля V2 — нет."""
    layers = {"": GateLayer.NONE, "store_marks": GateLayer.DISK_MARKERS}
    decision = gate.evaluate_inlock_gate(data, False, False)
    assert (decision.allowed, decision.reason) == (reason == "", reason)
    assert decision.layer is layers.get(reason, GateLayer.STORE_UNREADABLE)

def test_inlock_bundle_flags() -> None:
    """Ошибка bundle важнее привязки к bundle."""
    assert gate.evaluate_inlock_gate({}, True, False).reason == "bundle_layout"
    assert gate.evaluate_inlock_gate({}, True, True).reason == "bundle_unreadable"
    assert gate.evaluate_inlock_gate({}, False, True).layer is GateLayer.BUNDLE_SIBLING

def test_bundle_sibling_layouts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bundle находится напрямую и через симлинк каталога, без единого os.open."""
    store = _bundle(tmp_path / "bundle")
    (tmp_path / "alias").symlink_to(store.parent, target_is_directory=True)
    env = {"BRIDGE_SQ_CHECKPOINT_PATH": str(store.parent / "health.v2.json")}
    def forbidden(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("os.open запрещён")
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", forbidden)
        assert gate.has_bundle_sibling(store) == (True, False)
        assert gate.has_bundle_sibling(tmp_path / "alias" / store.name, env) == (True, False)
        assert gate.has_bundle_sibling(store.parent / "quota.json", env) == (False, False)
        assert gate.has_bundle_sibling(tmp_path / store.name, env) == (False, False)
    with pytest.raises(gate.SqStoreBoundError, match="bundle_layout"):
        gate.refuse_bound_store(store, {}, env)
    gate.refuse_bound_store(tmp_path / "quota.json", {}, env)
    (store.parent / "health.v2.json").unlink()
    assert gate.has_bundle_sibling(tmp_path / "alias" / store.name, env) == (True, False)

def test_bundle_sibling_lstat_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой lstat, отличный от ENOENT, считается ошибкой, а не отсутствием bundle."""
    store = _bundle(tmp_path / "bundle")
    real_lstat = os.lstat
    def denied(path: str | Path) -> os.stat_result:
        if Path(path).name == "health.v2.json":
            raise PermissionError(13, "denied")
        return real_lstat(path)
    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", denied)
        result = gate.has_bundle_sibling(store)
        binding = gate.inspect_cache_sq_binding(SimpleNamespace(path=store), {})
    assert result == (False, True)
    assert binding is CacheBinding.UNKNOWN

def test_cache_binding_without_path() -> None:
    """Чистый in-memory кэш свободен, непрозрачный персистентный — неизвестен."""
    assert gate.inspect_cache_sq_binding(SimpleNamespace(data={}), {}) is CacheBinding.UNBOUND
    for attr in ("_store", "save", "persist", "flush"):
        cache = SimpleNamespace(**{attr: None})
        assert gate.inspect_cache_sq_binding(cache, {}) is CacheBinding.UNKNOWN
    assert gate.inspect_cache_sq_binding(SimpleNamespace(path=7), {}) is CacheBinding.UNKNOWN

def test_cache_binding_with_path(tmp_path: Path) -> None:
    """Кэш с путём: ENOENT, bundle, метки SQ и нечитаемые файлы."""
    marked, broken, clean = (tmp_path / name for name in ("marked", "broken", "clean"))
    marked.write_text('{"mirror_epoch": 1}', encoding="utf-8")
    broken.write_text("{broken", encoding="utf-8")
    clean.write_text('{"mirror_version": 1}', encoding="utf-8")
    os.mkfifo(tmp_path / "fifo")
    (tmp_path / "link").symlink_to(clean)
    cases = [
        (tmp_path / "absent.json", CacheBinding.UNBOUND),
        (clean, CacheBinding.UNBOUND),
        (_bundle(tmp_path / "bundle"), CacheBinding.BOUND),
        (marked, CacheBinding.BOUND),
        (broken, CacheBinding.UNKNOWN),
        (tmp_path / "fifo", CacheBinding.UNKNOWN),
        (tmp_path / "link", CacheBinding.UNKNOWN),
    ]
    for path, expected in cases:
        for cache in (SimpleNamespace(path=path), SimpleNamespace(path=None, cache_path=str(path))):
            found = _bounded(lambda cache=cache: gate.inspect_cache_sq_binding(cache, {}))
            assert found is expected, path.name
    gate.refuse_bound_cache(SimpleNamespace(path=clean), {})
    for path, reason in ((marked, "cache_bound_to_sq"), (broken, "cache_binding_unknown")):
        with pytest.raises(gate.SqStoreBoundError, match=reason) as caught:
            gate.refuse_bound_cache(SimpleNamespace(path=path), {})
        assert caught.value.layer is GateLayer.CACHE_BINDING
