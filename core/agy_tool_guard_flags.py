"""Иммутабельный снимок десяти guard-флагов AGY с фоновой перезагрузкой.

Приоритет каждого флага: AGY dynamic_config -> env -> default. Hub-конфиг
не читается никогда. Горячий путь (`current()`) не выполняет ввода-вывода.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from core.agy_echo_projection import EchoMode
from core.agy_flag_config import AgyConfigOrigin, resolve_agy_bool_flag, select_agy_config_path
from core.agy_snapshot_limits import snapshot_read_limits, snapshot_size_error

_BOOL_FLAGS: Final = (
    ("BRIDGE_TOOL_JSON_REPAIR_ENABLED", "repair_enabled", False),
    ("BRIDGE_POST_CALL_CUTOFF_ENABLED", "post_call_cutoff_enabled", False),
    ("BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED", "cap_cutoff_enabled", False),
    ("BRIDGE_AGY_POST_CALL_TAIL_SCAN_ENABLED", "tail_scan_enabled", False),
    ("BRIDGE_AGY_ENVELOPE_NORMALIZATION_ENABLED", "envelope_hoist_enabled", False),
    ("BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED", "envelope_conflict_guard_enabled", True),
    ("BRIDGE_AGY_ECHO_DEDUP_ALL_TOOLS_ENABLED", "echo_dedup_all_tools_enabled", False),
)
_MODE_FLAGS: Final = (
    ("BRIDGE_AGY_ECHO_DEDUP_MODE", "echo_dedup_mode"),
    ("BRIDGE_AGY_EXACT_TOOL_RESULT_MODE", "exact_tool_result_mode"),
)
_ALLOWLIST_KEY: Final = "BRIDGE_AGY_REPEATABLE_TOOL_NAMES"
_ALLOWLIST_FIELD: Final = "repeatable_tool_names"
_FLAG_FIELDS: Final = (
    tuple((key, name) for key, name, _ in _BOOL_FLAGS)
    + _MODE_FLAGS
    + ((_ALLOWLIST_KEY, _ALLOWLIST_FIELD),)
)
_MODES: Final[Mapping[str, EchoMode]] = {"off": "off", "shadow": "shadow", "active": "active"}
_READ_ERRORS: Final = (OSError, ValueError, TypeError, RuntimeError, RecursionError)
_LOG: Final = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AgyToolGuardFlags:
    """Эффективные значения десяти флагов и сведения об их происхождении."""

    repair_enabled: bool = False
    post_call_cutoff_enabled: bool = False
    cap_cutoff_enabled: bool = False
    tail_scan_enabled: bool = False
    echo_dedup_mode: EchoMode = "off"
    exact_tool_result_mode: EchoMode = "off"
    envelope_hoist_enabled: bool = False
    envelope_conflict_guard_enabled: bool = True
    sources: tuple[tuple[str, str], ...] = ()
    selected_path: str | None = None
    corrupt: bool = False
    repeatable_tool_names: frozenset[str] = frozenset()
    echo_dedup_all_tools_enabled: bool = False


def _corrupt_flags(selected_path: str | None) -> AgyToolGuardFlags:
    """Fail-closed снимок: значения по умолчанию, env не подмешивается."""
    sources = tuple((key, "corrupt_fallback") for key, _ in _FLAG_FIELDS)
    return AgyToolGuardFlags(sources=sources, selected_path=selected_path, corrupt=True)


def _read_snapshot(selected: str, env: Mapping[str, str]) -> Mapping[str, object]:
    """Прочитать обычный файл без перехода по symlink и не больше лимита."""
    _, max_bytes = snapshot_read_limits(env)
    if (size_error := snapshot_size_error(selected, max_bytes)) is not None:
        raise ValueError(size_error)
    # O_NONBLOCK не даёт зависнуть на FIFO, подставленном вместо файла.
    fd = os.open(Path(selected).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("dynamic config is not a regular file")
        payload = stream.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise ValueError("dynamic config grew beyond the size limit")
    loaded = cast(object, json.loads(payload.decode("utf-8")))
    if not isinstance(loaded, dict):
        raise TypeError("dynamic config snapshot must be a JSON object")
    return cast("dict[str, object]", loaded)


def _resolve_mode(
    key: str, env: Mapping[str, str], snapshot: Mapping[str, object] | None, origin: AgyConfigOrigin
) -> tuple[EchoMode, str]:
    """Вычислить режим; недопустимое значение в файле помечает весь снимок повреждённым."""
    file_values = {} if snapshot is None else snapshot
    raw = file_values.get(key, env.get(key))
    mode = _MODES.get(raw.strip().lower()) if isinstance(raw, str) else None
    if key in file_values:
        return ("off", "corrupt_fallback") if mode is None else (mode, origin.path_source)
    return ("off", "default") if mode is None else (mode, "env")


def _resolve_allowlist(
    key: str, env: Mapping[str, str], snapshot: Mapping[str, object] | None, origin: AgyConfigOrigin
) -> tuple[frozenset[str], str]:
    if snapshot is not None and key in snapshot:
        raw = snapshot[key]
        if not isinstance(raw, list):
            return frozenset(), "corrupt_fallback"
        names: set[str] = set()
        for item in cast("list[object]", raw):
            if not isinstance(item, str) or not (name := item.strip()):
                return frozenset(), "corrupt_fallback"
            names.add(name)
        return frozenset(names), origin.path_source

    raw_env = env.get(key)
    if not isinstance(raw_env, str) or not raw_env.strip():
        return frozenset(), "default"
    items = frozenset(name for part in raw_env.split(",") if (name := part.strip()))
    return items, "env" if items else "default"


def _load_flags(env: Mapping[str, str], default_path: str | Path | None) -> AgyToolGuardFlags:
    """Собрать новый снимок из выбранного AGY-конфига и окружения."""
    selected: str | None = None
    try:
        selected, path_source = select_agy_config_path(
            env, default_path=default_path, allow_legacy_hub=False
        )
        snapshot = None if selected is None else _read_snapshot(selected, env)
    except _READ_ERRORS as exc:
        _LOG.debug("agy guard flags unreadable: %s", type(exc).__name__)
        return _corrupt_flags(selected)
    origin = AgyConfigOrigin(selected, path_source)
    values: dict[str, bool | EchoMode | frozenset[str]] = {}
    sources: list[tuple[str, str]] = []
    for key, name, default in _BOOL_FLAGS:
        res = resolve_agy_bool_flag(key, default=default, env=env, snapshot=snapshot, origin=origin)
        values[name] = res.value
        sources.append((key, res.source))
    for key, name in _MODE_FLAGS:
        values[name], source = _resolve_mode(key, env, snapshot, origin)
        sources.append((key, source))
    values[_ALLOWLIST_FIELD], source = _resolve_allowlist(_ALLOWLIST_KEY, env, snapshot, origin)
    sources.append((_ALLOWLIST_KEY, source))
    if any(source == "corrupt_fallback" for _, source in sources):
        return _corrupt_flags(selected)
    # Имена и типы values заданы таблицами флагов выше.
    return AgyToolGuardFlags(**values, sources=tuple(sources), selected_path=selected)  # pyright: ignore[reportArgumentType]


class AgyFlagSnapshotStore:
    """Держатель актуального снимка; диск читают только refresh() и фоновый поток."""

    def __init__(
        self, *, env: Mapping[str, str] | None = None, default_path: str | Path | None = None
    ) -> None:
        self._env: Mapping[str, str] = os.environ if env is None else env
        self._default_path: str | Path | None = default_path
        self._refresh_lock: threading.Lock = threading.Lock()
        self._lifecycle_lock: threading.Lock = threading.Lock()
        self._stop_event: threading.Event = threading.Event()
        self._thread: threading.Thread | None = None
        self._snapshot: AgyToolGuardFlags = AgyToolGuardFlags()
        _ = self.refresh()

    def current(self) -> AgyToolGuardFlags:
        """Вернуть ссылку на готовый снимок без блокировок и ввода-вывода."""
        return self._snapshot

    def refresh(self) -> AgyToolGuardFlags:
        """Перечитать конфиг и атомарно заменить снимок."""
        with self._refresh_lock:
            fresh = _load_flags(self._env, self._default_path)
            if fresh.corrupt and not self._snapshot.corrupt:
                _LOG.warning("agy guard flags fail-closed: path=%s", fresh.selected_path)
            self._snapshot = fresh
        return fresh

    def start(self) -> None:
        """Запустить фоновую перезагрузку; повторный вызов ничего не меняет."""
        with self._lifecycle_lock:
            alive = self._thread is not None and self._thread.is_alive()
            if alive and not self._stop_event.is_set():
                return
            self._stop_event = threading.Event()
            self._thread = threading.Thread(
                target=self._run, args=(self._stop_event,), name="agy-guard-flags", daemon=True
            )
            self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        """Разбудить фоновый поток и дождаться его завершения."""
        with self._lifecycle_lock:
            self._stop_event.set()
            if self._thread is None:
                return
            self._thread.join(timeout_s)
            if self._thread.is_alive():
                _LOG.warning("agy guard flags thread still alive after %.1fs", timeout_s)
                return
            self._thread = None

    def _run(self, stop_event: threading.Event) -> None:
        # Период задаётся AGY_FLAG_CACHE_TTL_S; TIMEOUT_MAX защищает wait() от inf.
        while not stop_event.wait(min(snapshot_read_limits(self._env)[0], threading.TIMEOUT_MAX)):
            try:
                _ = self.refresh()
            except Exception:  # поток не должен умирать и оставлять устаревший снимок
                _LOG.exception("agy guard flags refresh failed")
                self._snapshot = _corrupt_flags(self._snapshot.selected_path)


def format_agy_effective_flags(flags: AgyToolGuardFlags) -> str:
    """Сериализовать десять флагов и их источники для диагностики."""
    sources = dict(flags.sources)
    effective: dict[str, dict[str, bool | str | list[str]]] = {}
    for key, name in _FLAG_FIELDS:
        value = cast("bool | EchoMode | frozenset[str]", getattr(flags, name))
        effective[key] = {
            "value": sorted(value) if isinstance(value, frozenset) else value,
            "source": sources.get(key, "default"),
        }
    report = {"agy_effective_flags": effective, "selected_path": flags.selected_path}
    return json.dumps({**report, "corrupt": flags.corrupt}, ensure_ascii=False)
