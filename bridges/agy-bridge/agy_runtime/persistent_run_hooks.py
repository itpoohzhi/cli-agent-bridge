"""Делегированные хуки жизненного цикла Run для persistent-пула и cold-spawn."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import IO, cast

from core.agy_launch_policy import PolicyConfig, decide_launch
from core.agy_stderr_filter import filter_agy_stderr_lines, is_benign_agy_stderr_line
from core.stdio_resident.process_io import EOF as _STDIO_EOF, LINE as _STDIO_LINE, TIMEOUT as _STDIO_TIMEOUT

from .loss_contract_config import worker_bounds
from .persistent_fresh_rotate import acquire_with_fresh_guard
from .persistent_worker_adapter import AgyPersistentWorkerPool, StdioWriteError
from .persistent_worker_config import (
    PersistentAcquireRequest, PersistentLease, PersistentReleaseParams, RunCloseContext,
    RunPumpDrainContext, RunSpawnContext, compute_env_digest, persistent_worker_settings,
)

__all__ = [
    "RunCloseContext", "RunPumpDrainContext", "RunSpawnContext", "cancel_run_persistent",
    "close_run_resources", "drain_run_stderr", "feed_run_stdin", "finish_run_pump_drain",
    "iter_run_stdout_lines", "join_run_source", "reconcile_persistent_pool", "release_run_persistent",
    "resolve_run_chat_key", "start_run_process",
]

_LOGGER = logging.getLogger(__name__)


def _lease_of(run: object) -> PersistentLease | None:
    raw = cast(object, getattr(run, "_persistent_lease", None))
    return raw if isinstance(raw, PersistentLease) else None


def _proc_of(run: object) -> subprocess.Popen[bytes]:
    return cast(subprocess.Popen[bytes], getattr(run, "proc"))


def start_run_process(run: object, ctx: RunSpawnContext) -> float:
    """Арендовать persistent-слот или запустить cold-процесс; вернуть monotonic-время старта."""
    run_cid = str(cast(object, getattr(run, "run_cid", "")))
    for k, v in (
        ("_release_lock", threading.Lock()), ("_persistent_lease", None),
        ("_persistent_mode", False), ("_persistent_reused", False),
        ("_persistent_turn_ok", False), ("_persistent_cancelled", False), ("_persistent_resolved_cid", run_cid),
    ):
        setattr(run, k, v)
    cfg_path = ctx.config_path
    pw_cfg = worker_bounds(persistent_worker_settings(config_path=cfg_path), config_path=cfg_path)
    pool = cast(AgyPersistentWorkerPool, ctx.pool)
    if not pw_cfg.enabled:
        pool.reconcile_disabled()
    t0 = time.monotonic()
    try:
        lease: PersistentLease | None = None
        if pw_cfg.enabled and ctx.add_dir is None and not getattr(run, "_lossless_chunked", False):
            home = str(ctx.launch_env.get("HOME") or "")
            pol_cfg = PolicyConfig(
                skip_permissions_policy=str(ctx.launch_env.get("AGY_BRIDGE_SKIP_PERMISSIONS_POLICY", "scoped")),
                restrict_tools_in_plan=str(ctx.launch_env.get("AGY_BRIDGE_RESTRICT_TOOLS_IN_PLAN", "")).lower() in {"1", "true", "yes", "on"},
            )
            pol_seg = decide_launch(str(getattr(run, "mode", "agent")), ctx.cli_mode, ctx.zero_canon, pol_cfg).policy_digest_segment
            pol_seg += f"|slot={pw_cfg.docker_slot_sig}" if pw_cfg.docker_slot_sig else ""
            if getattr(run, "zero_canon_judge_agent", False):
                pol_seg += "|agent=zero-canon-judge"
            digest = compute_env_digest(
                ctx.cli_mode, ctx.zero_canon, home, ctx.settings_arg, launch_env=ctx.launch_env, policy_segment=pol_seg)
            req = PersistentAcquireRequest(
                chat_key=ctx.chat_key, cid=run_cid, model=ctx.model, effort=ctx.effort,
                cwd=ctx.work_dir, env_digest=digest,
                review_profile="zero-canon" if ctx.zero_canon else "standard",
                argv_builder=lambda: list(ctx.cmd), env=ctx.launch_env, resume_base_idx=ctx.resume_base_idx,
            )
            lease = acquire_with_fresh_guard(pool, req, pw_cfg)
        if lease is not None:
            setattr(run, "_persistent_lease", lease)
            setattr(run, "_persistent_mode", True)
            setattr(run, "_persistent_reused", lease.reused)
            setattr(run, "proc", lease.handle.proc)
            return t0
        if run_cid or ctx.chat_key:
            pool.evict_conversation(cid=run_cid, chat_key=ctx.chat_key)
        setattr(run, "proc", ctx.spawn_cold())
    except BaseException:
        ctx.on_cold_fail()
        raise
    return t0


def feed_run_stdin(run: object) -> None:
    """Подать промпт на stdin; для persistent-слота поток остаётся открытым."""
    stdin_line = str(cast(object, getattr(run, "stdin_line", "")))
    lease = _lease_of(run)
    if lease is not None:
        try:
            lease.handle.write(stdin_line.encode("utf-8"))
        except (StdioWriteError, BrokenPipeError, OSError, ValueError):
            rel = cast(Callable[..., None], getattr(run, "_release_persistent"))
            rel(success=False, cancel=True)
        return
    proc = _proc_of(run)
    stdin = proc.stdin
    try:
        if stdin is not None:
            _ = stdin.write(stdin_line.encode("utf-8"))
            stdin.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        if stdin is not None:
            try:
                stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
        proc.stdin = None


def drain_run_stderr(run: object, noise_re: re.Pattern[str]) -> None:
    """Считать хвост stderr для cold-spawn (не более 40 строк)."""
    head: list[str] = []
    stderr = cast(IO[bytes] | None, _proc_of(run).stderr)
    note_cap = cast(Callable[[str], None], getattr(run, "_note_capacity_line"))
    try:
        if stderr is not None:
            while True:
                raw = stderr.readline()
                if not raw or not isinstance(raw, (bytes, bytearray)):
                    break
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                note_cap(line)
                if noise_re.search(line) or is_benign_agy_stderr_line(line):
                    continue
                head.append(line)
                if len(head) > 40:
                    del head[0]
    except (OSError, ValueError) as exc:
        _LOGGER.debug("stderr drain stopped: %s", exc)
    err_box = cast(list[str], getattr(run, "err_box"))
    err_box.append("\n".join(head).strip())


def iter_run_stdout_lines(run: object) -> Iterator[str]:
    """Итератор строк stdout: прямой пайп (cold) или generation-очередь (persistent)."""
    lease = _lease_of(run)
    if lease is None:
        stdout = cast(IO[bytes] | None, _proc_of(run).stdout)
        if stdout is not None:
            while True:
                raw: bytes = stdout.readline()
                if not raw:
                    break
                yield raw.decode("utf-8", "replace").strip()
        return
    stop_watch = cast(threading.Event, getattr(run, "_stop_watch"))
    if lease.prefetched_init_line:
        init_line, lease.prefetched_init_line = lease.prefetched_init_line, ""
        yield init_line
    while not (stop_watch.is_set() or bool(getattr(run, "capacity_exhausted", ""))):
        kind, tagged = lease.handle.read_stdout_line_outcome(timeout_s=lease.pump_tick_s)
        if kind == _STDIO_LINE and tagged is not None:
            yield tagged.line.strip()
        elif kind == _STDIO_EOF or (kind == _STDIO_TIMEOUT and not lease.handle.is_alive()):
            return


def finish_run_pump_drain(run: object, ctx: RunPumpDrainContext) -> int:
    """Завершить окно SQLite-drain и вычислить код возврата хода (persistent или cold)."""
    lease = _lease_of(run)
    tail, proc_done = cast(object, getattr(run, "_tail")), cast(threading.Event, getattr(run, "_proc_done"))
    join_src = cast(Callable[..., None], getattr(run, "_join_source"))
    if lease is not None:
        t_exit, drain_w = time.monotonic(), min(lease.drain_window_s, ctx.drain_max_s)
        setattr(run, "_drain_t0", t_exit)
        for k, v in (
            ("drain_deadline", t_exit + drain_w),
            ("fast_complete_drain", lease.fast_drain_enabled),
            ("fast_drain_min_s", lease.fast_drain_min_s),
        ):
            setattr(tail, k, v)
        proc_done.set()
        join_src(t_exit, drain_window_s=drain_w)
        turn_ok = bool(getattr(run, "_persistent_turn_ok", False))
        if not turn_ok:
            if tail_err := lease.handle.stderr_tail().strip():
                kept, _ = filter_agy_stderr_lines(tail_err.splitlines())
                if kept_txt := "\n".join(kept).strip():
                    cast(list[str], getattr(run, "err_box")).append(kept_txt)
        return 0 if (ctx.result_ev and turn_ok) else 1
    try:
        rc: int | None = _proc_of(run).wait(timeout=ctx.proc_exit_wait_s)
    except subprocess.TimeoutExpired:
        rc = None
    time.sleep(0.05)
    t_exit = time.monotonic()
    drain_w = min(persistent_worker_settings(config_path=ctx.config_path).drain_window_s, ctx.drain_max_s)
    setattr(run, "_drain_t0", t_exit)
    setattr(tail, "drain_deadline", t_exit + drain_w)
    proc_done.set()
    join_src(t_exit, drain_window_s=drain_w)
    return (0 if ctx.result_ev else 1) if rc is None else rc


def join_run_source(
    run: object, t_exit: float, window: float, join_timeout_s: float, on_timeout: Callable[[str], None]
) -> None:
    """Дождаться потока транскрипта в бюджете окна drain и прервать активный SELECT."""
    tail = cast(object, getattr(run, "_tail"))
    thread = cast(object, getattr(tail, "thread"))
    if isinstance(thread, threading.Thread) and thread.ident is None:
        return
    join_fn = cast(Callable[..., None], getattr(thread, "join"))
    is_alive_fn = cast(Callable[[], bool], getattr(thread, "is_alive"))
    join_fn(timeout=max(0.0, t_exit + window - time.monotonic()))
    if not is_alive_fn():
        return
    cast(Callable[[], None], getattr(tail, "interrupt_active_query"))()
    join_fn(timeout=join_timeout_s)
    if is_alive_fn():
        on_timeout(str(cast(object, getattr(tail, "cid", "")))[:8] or "-")


def release_run_persistent(
    run: object, pool: AgyPersistentWorkerPool, config_path: Path, *, success: bool, cancel: bool
) -> None:
    """Идемпотентно вернуть или уничтожить persistent-слот под `_release_lock`."""
    lock = cast(threading.Lock, getattr(run, "_release_lock"))
    with lock:
        lease = _lease_of(run)
        if lease is None or lease.released:
            return
        if cancel:
            setattr(run, "_persistent_cancelled", True)
        cid = str(cast(object, getattr(run, "_persistent_resolved_cid", "")) or cast(object, getattr(run, "run_cid", "")))
        cancelled_now = bool(getattr(run, "_persistent_cancelled", False))
    pw_cfg = persistent_worker_settings(config_path=config_path)
    pool.release(
        lease,
        PersistentReleaseParams(
            success=bool(success and not cancel and not cancelled_now),
            cancel=cancel, cid=cid, still_enabled=pw_cfg.enabled, max_slots=pw_cfg.max_slots,
        ),
        last_step_idx=max((v for v in (getattr(run, "_last_step_index", None), getattr(getattr(run, "_tail", None), "last_step_idx", None),
            getattr(getattr(run, "_tail", None), "poll_watermark", 0) - 1) if type(v) is int and v >= 0), default=None),
    )


def cancel_run_persistent(run: object) -> None:
    """Аварийно отменить persistent-ход и вернуть/уничтожить арендованный слот."""
    cast(threading.Event, getattr(run, "_stop_watch")).set()
    cast(threading.Event, getattr(run, "_proc_done")).set()
    cast(Callable[..., None], getattr(run, "_release_persistent"))(success=False, cancel=True)


def close_run_resources(run: object, ctx: RunCloseContext) -> None:
    """Закрыть ресурсы хода: вернуть persistent-слот или убить группу cold-процесса."""
    cast(threading.Event, getattr(run, "_stop_watch")).set()
    cast(threading.Event, getattr(run, "_proc_done")).set()
    tail = cast(object, getattr(run, "_tail"))
    cast(Callable[[], None], getattr(tail, "interrupt_active_query"))()
    cast(Callable[[], None], getattr(cast(object, getattr(run, "controller")), "close"))()
    if _lease_of(run) is not None:
        cancelled = bool(getattr(run, "_persistent_cancelled", False))
        exhausted = bool(getattr(run, "capacity_exhausted", ""))
        turn_ok = bool(getattr(run, "_persistent_turn_ok", False) and not cancelled and not exhausted)
        cast(Callable[..., None], getattr(run, "_release_persistent"))(success=turn_ok, cancel=cancelled)
    else:
        proc = _proc_of(run)
        ctx.kill_group(proc)
        ctx.unregister_proc(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    thread = cast(object, getattr(tail, "thread"))
    is_alive_fn = cast(Callable[[], bool], getattr(thread, "is_alive"))
    if is_alive_fn() and thread is not threading.current_thread():
        cast(Callable[..., None], getattr(thread, "join"))(timeout=ctx.join_timeout_s)


def resolve_run_chat_key(ctx: Mapping[str, object]) -> str:
    """Извлечь нормализованный ключ сессии хода (sess_key > explicit_state.session_key > chat_id)."""
    sess_key = ctx.get("sess_key")
    if isinstance(sess_key, (tuple, list)):
        parts = [s for p in cast(tuple[object, ...] | list[object], sess_key) if p is not None and (s := str(p).strip())]
        if parts:
            return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()[:32]
    elif isinstance(sess_key, str):
        if s_key := sess_key.strip():
            return hashlib.sha256(json.dumps(s_key, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]
    elif sess_key:
        return hashlib.sha256(json.dumps(str(sess_key), ensure_ascii=False).encode("utf-8")).hexdigest()[:32]
    exp_st = ctx.get("explicit_state")
    if exp_st is not None and bool(getattr(exp_st, "handled", False)):
        if exp_key := str(cast(object, getattr(exp_st, "session_key", "")) or "").strip():
            return exp_key
    return str(ctx.get("chat_id") or "").strip()


def reconcile_persistent_pool(pool: AgyPersistentWorkerPool, config_path: Path) -> None:
    """Evict idle persistent pool immediately when flag or docker slot changes."""
    cfg = worker_bounds(persistent_worker_settings(config_path=config_path), config_path=config_path)
    _ = pool.health_snapshot(enabled=cfg.enabled, cfg=cfg)
