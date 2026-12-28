"""Подключение снимка политики AGY к универсальному live-парсеру."""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Mapping
from threading import Event, Lock, current_thread
from typing import Literal

from core.agy_flag_config import load_agy_turn_policy
from core.agy_tool_guard_flags import AgyFlagSnapshotStore, AgyToolGuardFlags
from core.agy_turn_policy import AgyTurnPolicy, format_effective_policy_receipt
from core.request_id import current_request_id, sanitize_upstream_request_id
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.tool_post_call_policy import EchoPolicyMode, PostCallPolicy

__all__ = (
    "agy_post_call_policy", "build_agy_live_bridge", "get_default_flag_store", "reset_default_flag_store",
    "format_cold_live_invalidated_err", "load_live_turn_policy",
    "log_effective_policy_if_enabled", "log_turn_outcome_correlation", "resolve_turn_req_id",
)

_logger = logging.getLogger(__name__)
_default_flag_store: AgyFlagSnapshotStore | None = None
_flag_store_lock = Lock()
_PolicyEvent = Literal["startup", "reload", "disabled", "snapshot"]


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


def load_live_turn_policy(
    *, env: Mapping[str, str] | None = None, generation: int = 0,
) -> AgyTurnPolicy:
    """Загрузить снимок из контура AGY."""
    return load_agy_turn_policy(env=env, generation=generation)


def _log_effective_policy(
    policy: AgyTurnPolicy, event: _PolicyEvent, flags: AgyToolGuardFlags | None,
    *, req_id: str | None = None,
) -> dict[str, object] | None:
    if not policy.diagnostics_enabled:
        return None
    turn_flags = None if flags is None else {
        "cap_cutoff_enabled": flags.cap_cutoff_enabled,
        "post_call_cutoff_enabled": flags.post_call_cutoff_enabled,
        "tool_json_repair_enabled": flags.repair_enabled,
    }
    receipt = format_effective_policy_receipt(policy, event=event, turn_flags=turn_flags)
    if req_id is not None:
        safe_req_id = sanitize_upstream_request_id(req_id) or "none"
        _logger.info("agy_effective_policy req_id=%s receipt=%s",
                     safe_req_id, receipt, extra={"req_id": safe_req_id, "receipt": receipt})
    else:
        _logger.info("agy_effective_policy receipt=%s", receipt, extra={"receipt": receipt})
    return receipt


def log_effective_policy_if_enabled(
    policy: AgyTurnPolicy, *, event: _PolicyEvent = "snapshot",
    flags: AgyToolGuardFlags | None = None,
) -> dict[str, object] | None:
    """Записать разрешённые поля снимка при включённой диагностике."""
    return _log_effective_policy(policy, event, flags)


def log_turn_outcome_correlation(
    policy: AgyTurnPolicy, *, req_id: str, lane: str, outcome: str,
) -> None:
    """Связать существующий исход хода с запросом и снимком политики."""
    if not policy.diagnostics_enabled:
        return
    fields = {
        "req_id": sanitize_upstream_request_id(req_id) or "none",
        "lane": sanitize_upstream_request_id(lane) or "none",
        "outcome": sanitize_upstream_request_id(outcome) or "none",
        "generation": policy.generation,
    }
    _logger.info(
        "agy_turn_outcome_correlation req_id=%(req_id)s lane=%(lane)s "
        "outcome=%(outcome)s generation=%(generation)d",
        fields, extra=fields,
    )


def resolve_turn_req_id(req_id: str = "") -> str:
    """Выбрать явный идентификатор или взять его из контекста в начале хода."""
    return req_id or current_request_id.get() or ""


_resolve_req_id = resolve_turn_req_id


def format_cold_live_invalidated_err(
    exc: Exception, *, req_id: str = "", policy: AgyTurnPolicy | None = None,
) -> str:
    """Дополнить диагностику холодного отказа и сохранить прежний текст ошибки."""
    if policy is not None and policy.diagnostics_enabled:
        log_turn_outcome_correlation(
            policy, req_id=resolve_turn_req_id(req_id),
            lane="cold", outcome="live_invalidated",
        )
    return str(exc)[:500]


def build_agy_live_bridge(
    *,
    emulate_tools: bool,
    sse_writer: Callable[[str, str], object] | None,
    tool_schemas: Mapping[str, object] | None = None,
    tool_choice: object = None,
    flag_store: AgyFlagSnapshotStore | None = None,
    turn_policy: AgyTurnPolicy | None = None,
    req_id: str = "",
) -> LiveToolStreamBridge:
    """Зафиксировать политику AGY на весь ход с эмуляцией инструментов."""
    flags = None
    if emulate_tools:
        store = get_default_flag_store() if flag_store is None else flag_store
        flags = store.current()
    if turn_policy is not None and turn_policy.diagnostics_enabled:
        resolved = resolve_turn_req_id(req_id)
        _ = _log_effective_policy(turn_policy, "snapshot", flags, req_id=resolved)
    if flags is None:
        if turn_policy is None:
            return LiveToolStreamBridge(
                emulate_tools=emulate_tools, sse_writer=sse_writer,
                tool_schemas=tool_schemas, tool_choice=tool_choice,
            )
        post_call_policy = PostCallPolicy(envelope_reconstruct_enabled=turn_policy.envelope_reconstruct_enabled)
    else:
        post_call_policy = agy_post_call_policy(flags)
        if turn_policy is not None:
            post_call_policy = dataclasses.replace(
                post_call_policy,
                envelope_reconstruct_enabled=turn_policy.envelope_reconstruct_enabled,
            )
    return LiveToolStreamBridge.from_policy(
        emulate_tools=emulate_tools,
        sse_writer=sse_writer,
        post_call_policy=post_call_policy,
        tool_schemas=tool_schemas,
        tool_choice=tool_choice,
    )
