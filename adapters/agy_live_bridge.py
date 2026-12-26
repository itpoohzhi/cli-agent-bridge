"""Подключение снимка политики AGY к универсальному live-парсеру."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from threading import Event, Lock, current_thread

from core.agy_tool_guard_flags import AgyFlagSnapshotStore, AgyToolGuardFlags
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.tool_post_call_policy import EchoPolicyMode, PostCallPolicy

__all__ = (
    "agy_post_call_policy", "build_agy_live_bridge", "get_default_flag_store", "reset_default_flag_store",
)

_default_flag_store: AgyFlagSnapshotStore | None = None
_flag_store_lock = Lock()


class _LiveFlagSnapshotStore(AgyFlagSnapshotStore):
    def _run(self, stop_event: Event) -> None:
        # Отличаем поток адаптера от отдельного потока HTTP-моста в том же процессе.
        current_thread().name = "agy-live-guard-flags"
        super()._run(stop_event)


def get_default_flag_store() -> AgyFlagSnapshotStore:
    """Инициализировать общий снимок и запустить его фоновое обновление."""
    global _default_flag_store
    if (store := _default_flag_store) is not None:
        return store
    with _flag_store_lock:
        if _default_flag_store is None:
            store = _LiveFlagSnapshotStore()
            store.start()
            _default_flag_store = store
        return _default_flag_store


def reset_default_flag_store() -> None:
    """Остановить обновление и сбросить общий снимок между тестами."""
    global _default_flag_store
    with _flag_store_lock:
        if _default_flag_store is not None:
            _default_flag_store.stop()
            _default_flag_store = None


def agy_post_call_policy(flags: AgyToolGuardFlags) -> PostCallPolicy:
    """Перенести guard-флаги AGY, сохранив стандартные лимиты диагностики."""
    return PostCallPolicy(
        cutoff_enabled=flags.post_call_cutoff_enabled,
        json_repair_enabled=flags.repair_enabled,
        tail_scan_enabled=flags.tail_scan_enabled,
        envelope_normalization_enabled=flags.envelope_hoist_enabled,
        envelope_conflict_guard_enabled=flags.envelope_conflict_guard_enabled,
        echo_dedup_mode=EchoPolicyMode(flags.echo_dedup_mode),
    )


def build_agy_live_bridge(
    *,
    emulate_tools: bool,
    sse_writer: Callable[[str, str], object] | None,
    tool_schemas: Mapping[str, object] | None = None,
    tool_choice: object = None,
    flag_store: AgyFlagSnapshotStore | None = None,
) -> LiveToolStreamBridge:
    """Зафиксировать политику AGY на весь ход с эмуляцией инструментов."""
    policy = None
    if emulate_tools:
        store = get_default_flag_store() if flag_store is None else flag_store
        policy = agy_post_call_policy(store.current())
    if policy is not None:
        return LiveToolStreamBridge.from_policy(
            emulate_tools=emulate_tools,
            sse_writer=sse_writer,
            post_call_policy=policy,
            tool_schemas=tool_schemas,
            tool_choice=tool_choice,
        )
    return LiveToolStreamBridge(
        emulate_tools=emulate_tools,
        sse_writer=sse_writer,
        tool_schemas=tool_schemas,
        tool_choice=tool_choice,
    )
