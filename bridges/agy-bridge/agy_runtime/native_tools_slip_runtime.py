"""Тонкие хуки политики нативных инструментов для AGY-рантайма."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sized
from pathlib import Path
from typing import cast

from core.agy_native_tools_slip_policy import (
    SlipInput,
    build_slip_retry_prompt,
    evaluate_native_tools_slip,
    is_native_tools_slip_guard_enabled,
    reinforce_emulate_prompt,
)

from core.prompt_budget_policy import resolve_ctx_prompt

__all__ = ("maybe_reinforce_ctx_prompts", "maybe_handle_native_tools_slip")


def _has_attachments(ctx: dict[str, object], has_attachments: bool | None = None) -> bool:
    """Учесть как явные вложения, так и каталог staging."""
    if has_attachments is not None:
        return bool(has_attachments)
    return bool(ctx.get("images") or ctx.get("img_dir") or ctx.get("add_dir") or ctx.get("has_attachments"))


def maybe_reinforce_ctx_prompts(
    ctx: dict[str, object], config_path: Path | None, *, has_attachments: bool | None = None,
) -> bool:
    """Усилить оба промпта только при включённой эмуляции."""
    if not ctx.get("emulate_tools") or ctx.get("zero_canon"):
        return False
    if not is_native_tools_slip_guard_enabled(config_path):
        return False
    for key in ("prompt", "full_prompt"):
        val = ctx.get(key)
        if key == "prompt" or (isinstance(val, str) and val.strip()):
            ctx[key] = reinforce_emulate_prompt(
                str(ctx.get(key) or ""), emulate_tools=True,
                has_attachments=_has_attachments(ctx, has_attachments), zero_canon=False, enabled=True,
            )
    return True


def _stderr_tail(run: object) -> str:
    """Безопасно прочитать stderr обычного или резидентного запуска."""
    try:
        raw: object = getattr(run, "err_box", ())
        if isinstance(raw, str):
            tail = raw
        elif isinstance(raw, Iterable):
            tail = "\n".join(str(item) for item in cast(Iterable[object], raw) if item)
        else:
            tail = ""
        if tail.strip():
            return tail
    except Exception:
        pass
    try:
        lease: object = getattr(run, "_persistent_lease", None)
        handle: object = getattr(lease, "handle", None)
        reader: object = getattr(handle, "stderr_tail", None)
        tail_value: object = cast(Callable[[], object], reader)() if callable(reader) else ""
        return tail_value if isinstance(tail_value, str) else ""
    except Exception:
        return ""


def _integer(value: object) -> int:
    """Нормализовать счётчик без падения на неполном результате."""
    try:
        return int(value) if isinstance(value, (int, float, str)) else 0
    except (ValueError, OverflowError):
        return 0


def _tool_names(raw: object) -> tuple[str, ...]:
    """Имена нативных tool-событий: только непустые строки."""
    if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes)):
        return ()
    return tuple(x for x in raw if isinstance(x, str) and x.strip())


def _slip_input(
    ctx: dict[str, object], run: object, out: dict[str, object],
    has_attachments: bool | None, stream_committed: bool | None,
) -> SlipInput:
    """Собрать неизменяемые признаки для общей политики."""
    calls = out.get("tool_calls")
    count = len(calls) if isinstance(calls, Sized) else 0
    return SlipInput(
        emulate_tools=bool(ctx.get("emulate_tools")),
        has_attachments=_has_attachments(ctx, has_attachments), zero_canon=bool(ctx.get("zero_canon")),
        state=str(out.get("state") or ""), rc=_integer(out.get("rc")),
        text=str(out.get("text") or ""), tool_calls_count=count,
        tool_events=_integer(out.get("tool_events")), err=str(out.get("err") or ""),
        stderr_tail=_stderr_tail(run),
        stream_committed=bool(stream_committed) or bool(ctx.get("stream_committed")),
        retry_attempt=_integer(ctx.get("_native_tools_slip_retries")),
        native_tool_names=_tool_names(out.get("tool_event_names")),
    )


def maybe_handle_native_tools_slip(
    ctx: dict[str, object], run: object, out: dict[str, object], *,
    config_path: Path | None, invalidate_cid_fn: Callable[[], None],
    log_fn: Callable[[str], None],
    has_attachments: bool | None = None, stream_committed: bool | None = None,
) -> bool:
    """Отбросить отравленный cid и повторить ход либо вернуть явную ошибку."""
    if not ctx.get("emulate_tools") or ctx.get("zero_canon"):
        return False
    if not is_native_tools_slip_guard_enabled(config_path):
        return False
    inp = _slip_input(ctx, run, out, has_attachments, stream_committed)
    verdict = evaluate_native_tools_slip(inp, enabled=True)
    if not verdict.slipped:
        return False
    log_fn(
        f"native_tools_slip_detected reason={verdict.reason.value} "
        + f"action={verdict.action} tool_events={inp.tool_events} "
        + f"stream_committed={inp.stream_committed}"
    )
    invalidate_cid_fn()
    ctx["hot_resumed"], ctx["conversation_id"] = False, ""
    if verdict.action == "retry_fresh_cid":
        ctx["_native_tools_slip_retries"] = inp.retry_attempt + 1
        base_full_prompt = reinforce_emulate_prompt(
            resolve_ctx_prompt(ctx, "full_prompt") or str(ctx.get("prompt") or ""),
            emulate_tools=True, has_attachments=inp.has_attachments, zero_canon=False, enabled=True,
        )
        recovery = build_slip_retry_prompt(
            base_full_prompt, has_attachments=inp.has_attachments, reason=verdict.reason,
        )
        ctx["prompt"] = ctx["full_prompt"] = recovery
        return True
    if verdict.action == "fail_closed_error":
        out.update(
            state="agy_error", rc=1, err=verdict.error_message,
            native_tools_slip=verdict.reason.value,
            native_tools_slip_tool_events=inp.tool_events, tool_events=0,
        )
    return False
