"""Runtime-гейт B-10: запрет файлового писателя, когда хранилище принадлежит SQ/V2."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Final, cast

from core.bridge_env_schema import BridgeEnvError, validate_quarantine_v2_binding

B10_CODE: Final[str] = "QUARANTINE_V2_FILE_WRITER_FORBIDDEN"
MAX_DYNAMIC_CONFIG_BYTES: Final[int] = 65536
_TRUE, _FALSE = frozenset({"1", "true", "yes", "on"}), frozenset({"0", "false", "no", "off"})
_SQ_ENABLED_ENV_KEYS = ("BRIDGE_SLIDING_QUARANTINE_ENABLED", "BRIDGE_SQ_ENABLED")
_SQ_ENABLED_JSON_KEYS = (*_SQ_ENABLED_ENV_KEYS, "enabled")
_SQ_STORE_TOP_KEYS = frozenset({"mirror_boot_id", "mirror_epoch", "_sq_overlays"})
_SQ_ENTRY_KEYS = frozenset({"mirror_boot_id", "mirror_epoch"})
_PERSISTENT_ATTRS = ("_store", "save", "persist", "flush")
_OPEN_FLAGS: Final[int] = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)

class GateLayer(str, Enum):
    NONE = "none"
    ENV = "env"
    DYNAMIC_CONFIG = "dynamic_config"
    CACHE_BINDING = "cache_binding"
    DISK_MARKERS = "disk_markers"
    BUNDLE_SIBLING = "bundle_sibling"
    STORE_UNREADABLE = "store_unreadable"

class SqSwitch(str, Enum):
    OFF = "off"
    ON = "on"
    UNREADABLE = "unreadable"

class CacheBinding(str, Enum):
    UNBOUND = "unbound"
    BOUND = "bound"
    UNKNOWN = "unknown"

@dataclass(frozen=True, slots=True)
class GateDecision:
    allowed: bool
    code: str
    reason: str
    layer: GateLayer

class SqStoreBoundError(RuntimeError):
    def __init__(self, reason: str, layer: GateLayer) -> None:
        """Сохраняет код, причину и слой отказа."""
        super().__init__(f"{B10_CODE}: {reason} (layer={layer.value})")
        self.code: str = B10_CODE
        self.reason: str = reason
        self.layer: GateLayer = layer

def _read_json_object(path: Path, limit: int | None) -> dict[str, object] | None:
    """Читает JSON-объект одним неблокирующим open: нет файла — {}, любой сбой — None."""
    try:
        with open(path, "rb", opener=lambda name, _: os.open(name, _OPEN_FLAGS)) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            raw = stream.read(-1 if limit is None else limit + 1)
        if limit is not None and len(raw) > limit:
            return None
        loaded: object = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        return {} if isinstance(exc, FileNotFoundError) else None
    return cast("dict[str, object]", loaded) if isinstance(loaded, dict) else None

def dynamic_config_path(env: Mapping[str, str]) -> Path:
    """Возвращает путь к dynamic_config.json."""
    return Path(env.get("BRIDGE_DYNAMIC_CONFIG_PATH") or os.path.expanduser("~/.config/cli-agent-bridge/dynamic_config.json"))

def read_dynamic_switch(env: Mapping[str, str]) -> SqSwitch:
    """Читает флаг SQ из dynamic_config.json без кэша; только отсутствие файла даёт OFF."""
    data = _read_json_object(dynamic_config_path(env), MAX_DYNAMIC_CONFIG_BYTES)
    if data is None:
        return SqSwitch.UNREADABLE
    found = [data[key] for key in _SQ_ENABLED_JSON_KEYS if key in data]
    if not found:
        nested = data.get("sliding_quarantine", {})
        section = cast("dict[str, object]", nested) if isinstance(nested, dict) else None
        found = [None if section is None else section.get("enabled", False)]
    return (SqSwitch.ON if found[0] else SqSwitch.OFF) if isinstance(found[0], bool) else SqSwitch.UNREADABLE

def _env_sq_switch(env: Mapping[str, str]) -> SqSwitch:
    """Определяет флаг SQ по env: решает первый присутствующий ключ."""
    for key in _SQ_ENABLED_ENV_KEYS:
        if key in env:
            value = env[key].strip().lower()
            return SqSwitch.ON if value in _TRUE else (SqSwitch.OFF if value in _FALSE else SqSwitch.UNREADABLE)
    return SqSwitch.OFF

def evaluate_prelock_gate(env: Mapping[str, str], switch: SqSwitch) -> GateDecision:
    """Решение до взятия блокировки: привязка env, затем флаги env и dynamic_config."""
    try:
        validate_quarantine_v2_binding(env)
    except BridgeEnvError:
        return GateDecision(False, B10_CODE, "env_binding", GateLayer.ENV)
    for state, layer in ((_env_sq_switch(env), GateLayer.ENV), (switch, GateLayer.DYNAMIC_CONFIG)):
        if state is not SqSwitch.OFF:
            return GateDecision(False, B10_CODE, "sq_switch" if state is SqSwitch.ON else "config_unreadable", layer)
    return GateDecision(True, "", "", GateLayer.NONE)

def refuse_bound_process(env: Mapping[str, str]) -> None:
    """Бросает SqStoreBoundError, если процесс привязан к SQ."""
    decision = evaluate_prelock_gate(env, read_dynamic_switch(env))
    if not decision.allowed:
        raise SqStoreBoundError(decision.reason, decision.layer)

def has_bundle_sibling(path: Path, env: Mapping[str, str] | None = None) -> tuple[bool, bool]:
    """Возвращает (is_bound, is_error) по соседнему health.v2.json; только lstat, без open."""
    real = Path(os.path.realpath(path))
    if real.name != "cooldowns.v2.json":
        return False, False
    if env and (cp := env.get("BRIDGE_SQ_CHECKPOINT_PATH")):
        cp_real = Path(os.path.realpath(cp))
        if cp_real.name == "health.v2.json" and cp_real.parent == real.parent:
            return True, False
    try:
        os.lstat(real.parent / "health.v2.json")
    except OSError as exc:
        return False, not isinstance(exc, FileNotFoundError)
    return True, False

def evaluate_inlock_gate(data: Mapping[str, object], bundle_bound: bool, bundle_error: bool) -> GateDecision:
    """Решение под блокировкой по всем ключам хранилища, до фильтрации просроченных."""
    if bundle_error or bundle_bound:
        reason = "bundle_unreadable" if bundle_error else "bundle_layout"
        return GateDecision(False, B10_CODE, reason, GateLayer.BUNDLE_SIBLING)
    for key in sorted(data.keys() & (_SQ_STORE_TOP_KEYS | {"_tombstones"})):
        if key not in _SQ_ENTRY_KEYS and not isinstance(data[key], dict):
            return GateDecision(False, B10_CODE, "store_unreadable", GateLayer.STORE_UNREADABLE)
        if key in _SQ_ENTRY_KEYS or data[key]:
            return GateDecision(False, B10_CODE, "store_marks", GateLayer.DISK_MARKERS)
    for value in data.values():
        entry = cast("dict[str, object]", value) if isinstance(value, dict) else {}
        if entry.get("reason") == "sliding_quarantine" or not _SQ_ENTRY_KEYS.isdisjoint(entry):
            return GateDecision(False, B10_CODE, "store_marks", GateLayer.DISK_MARKERS)
    return GateDecision(True, "", "", GateLayer.NONE)

def refuse_bound_store(path: Path, data: Mapping[str, object], env: Mapping[str, str] | None = None) -> None:
    """Бросает SqStoreBoundError, если файл хранилища принадлежит SQ."""
    decision = evaluate_inlock_gate(data, *has_bundle_sibling(path, env))
    if not decision.allowed:
        raise SqStoreBoundError(decision.reason, decision.layer)

def inspect_cache_sq_binding(cache: object, env: Mapping[str, str]) -> CacheBinding:
    """Определяет привязку кэша к SQ; непрозрачный персистентный backend — UNKNOWN."""
    raw_path: object = getattr(cache, "path", None)
    if raw_path is None:
        raw_path = getattr(cache, "cache_path", None)
    if raw_path is None:
        return CacheBinding.UNKNOWN if any(hasattr(cache, a) for a in _PERSISTENT_ATTRS) else CacheBinding.UNBOUND
    if not isinstance(raw_path, (Path, str)):
        return CacheBinding.UNKNOWN
    bound, error = has_bundle_sibling(Path(raw_path), env)
    data = None if bound or error else _read_json_object(Path(raw_path), None)
    if data is None:
        return CacheBinding.BOUND if bound else CacheBinding.UNKNOWN
    return CacheBinding.UNBOUND if evaluate_inlock_gate(data, False, False).allowed else CacheBinding.BOUND

def refuse_bound_cache(cache: object, env: Mapping[str, str]) -> None:
    """Бросает SqStoreBoundError, если кэш привязан к SQ или привязка неизвестна."""
    binding = inspect_cache_sq_binding(cache, env)
    if binding is not CacheBinding.UNBOUND:
        raise SqStoreBoundError("cache_bound_to_sq" if binding is CacheBinding.BOUND else "cache_binding_unknown", GateLayer.CACHE_BINDING)
