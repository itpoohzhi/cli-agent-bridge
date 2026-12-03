"""Диагностика ввода/вывода дочернего `claude -p` (T-06, AD-006, VER-006).

Тонкая обвязка над `core.stdio_resident.child_diagnostics`: фиксирует, принял ли
дочерний процесс промпт через stdin, видел ли вывод, и при сбое отдаёт
редактированный payload без промпта и секретов.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Mapping

from core.stdio_resident.child_diagnostics import ChildTurnDiagnostics, parse_child_diagnostics_config


def create_run_input_tracker(
    prompt: str,
    emit_fn: Callable[[dict[str, object]], None] | None = None,
    env: Mapping[str, str] | None = None,
) -> ChildTurnDiagnostics:
    """Создать трекер хода; параметры диагностики читаются из env (SSOT: child_diagnostics)."""
    config = parse_child_diagnostics_config(os.environ if env is None else env)
    return ChildTurnDiagnostics(config, prompt_fragments=(prompt,), emit_fn=emit_fn)


def feed_prompt_with_diagnostics(proc: Any, prompt: str, tracker: ChildTurnDiagnostics) -> None:
    """Записать промпт в stdin и закрыть его; ошибки stdin глотаются и фиксируются в трекере."""
    try:
        proc.stdin.write(prompt.encode("utf-8"))
        proc.stdin.close()
    except OSError as exc:  # BrokenPipeError является подклассом OSError
        tracker.mark_stdin_write_error(exc)
        return
    tracker.mark_input_accepted()


def finalize_run_diagnostics(
    tracker: ChildTurnDiagnostics,
    *,
    exit_code: int | None,
    stderr_text: str = "",
    reason: str = "",
) -> dict[str, object] | None:
    """Вернуть redacted-payload сбоя или None при чистом завершении с выводом."""
    if stderr_text:
        tracker.stderr_collector.feed(stderr_text.encode("utf-8", "replace"))
    if exit_code == 0 and tracker.output_seen and not tracker.stdin_write_error:
        return None
    return tracker.emit_failure(exit_code=exit_code, reason=reason)
