"""Wire-protocol execution bridge between ResidentBridgeRuntime and StdioProtocolDriver."""
from __future__ import annotations
# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false
import inspect
import logging
import os
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, suppress
from dataclasses import replace
from typing import Any, cast
from core.agy_egress_env import apply_agy_egress_env
from core.exec_profile_claude_wire import is_claude_server_exec
from core.exec_profile_resident import sanitize_exec_spawn_env
from core.resident_canonical import _fail_if
from core.stdio_resident.claude_rewriter_proxy import SettingsMode
from core.stdio_resident.claude_thinking_rewriter import maybe_wire_thinking_off_rewriter, should_use_thinking_off_rewriter
from core.stdio_resident.codex_commentary_continue import stream_with_commentary_continuation
from core.stdio_resident.codex_commentary_policy import read_commentary_mode
from core.stdio_resident.disconnect_guard import check_cancel_event
from core.stdio_resident.mcp_capture_server import McpLoopbackServer, TurnMcpSessionSpec, TurnWireSessionScope
from core.stdio_resident.mcp_tool_capture import McpToolCaptureSession
from core.stdio_resident.process_io import TIMEOUT, poisoned_kill_grace_s, write_turn_input
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_poll_slice import PollSliceOptions, assert_child_alive, read_next_with_poll_slice, resolve_keepalive_interval_s
from core.stdio_resident.runtime_types import PreDispatchResidentError, ResidentCancelledError, ResidentStreamError, TurnTimeoutError
from core.stdio_resident.session_manager import _build_cancel_payload, _track_fsm_ids
from core.stdio_resident.activity_kinds import useful_activity_kind as _useful_activity_kind
from core.stdio_resident.slot_mcp_gateway import build_or_reuse_turn_mcp_context, default_slot_mcp_registry
from core.stdio_resident.terminal_reconcile import TerminalTextReconciler, should_reconcile_protocol
from core.stdio_resident.turn_binding import TurnBindingError, verify_binding_receipt
from core.stdio_resident.turn_deadlines import _TurnDeadlines, _resolve_deadlines
logger = logging.getLogger(__name__)
def _resolve_spawn_env(driver: Any, fwd_env: Mapping[str, str], iso: Any) -> dict[str, str] | None:
    base_env = {**os.environ, **fwd_env}
    if iso.active:
        return cast(dict[str, str] | None, iso.env(base_env))
    if callable(build_env := getattr(driver, "build_env", None)):
        built = dict(cast(Mapping[str, str], build_env(base_env, turn_sandbox=None)))
        return built if fwd_env or built != base_env else None
    return dict(fwd_env) if fwd_env else None
def prepare_runtime_spec(driver: Any, envelope: Any, base_argv: list[str], iso: Any) -> tuple[list[str], str, dict[str, str] | None]:
    ver = getattr(driver, "verify_environment", None)
    if callable(ver):
        ok, reason = cast(tuple[bool, str], ver())
        _fail_if(not ok, RuntimeError(reason if reason else "driver environment verification failed"))
    sb_fn = getattr(driver, "build_sandbox_args", None)
    sb_args = list(cast(list[str], sb_fn())) if callable(sb_fn) else []
    iso_argv = list(iso.argv(list(base_argv), envelope.model, envelope.effort))
    argv = iso_argv + [f for f in sb_args if not bool({f} & set(iso_argv))]
    cwd = str(iso.cwd) if all((bool(iso.active), bool(iso.cwd))) else str(envelope.cwd_norm)
    spawn_env = _resolve_spawn_env(driver, envelope.fwd_env, iso)
    if _driver_protocol(driver) == "agy-stream-json" and (iso.active or spawn_env is None):
        candidate_env = {**os.environ, **envelope.fwd_env} if spawn_env is None else spawn_env
        spawn_env = apply_agy_egress_env(candidate_env, source_env=os.environ)
    model, effort = str(getattr(envelope, "model", "") or ""), str(getattr(envelope, "effort", "") or "")
    exec_plan = getattr(envelope, "exec_plan", None)
    settings_mode: SettingsMode = "explicit_only" if (is_claude_server_exec(exec_plan) and exec_plan.effective_profile == "ro") else "standard"
    if _driver_protocol(driver) == "claude-stream-json" and should_use_thinking_off_rewriter(model, effort, os.environ):
        candidate_env = {**os.environ, **envelope.fwd_env} if spawn_env is None else spawn_env
        if maybe_wire_thinking_off_rewriter(candidate_env, model, effort, control_env=os.environ, settings_mode=settings_mode):
            spawn_env = candidate_env
    if exec_plan is not None and exec_plan.execution_mode == "server":
        _fail_if(not exec_plan.canonical_cwd, PreDispatchResidentError("invalid_exec_cwd", 400))
        cwd, spawn_env = cast(str, exec_plan.canonical_cwd), sanitize_exec_spawn_env(os.environ if spawn_env is None else spawn_env)
    return argv, cwd, spawn_env
def _read_next(handle: Any, timeout_s: float) -> tuple[str, Any]:
    fn = next((getattr(handle, a, None) for a in ("read_line_outcome", "read_stdout_line_outcome") if callable(getattr(handle, a, None))), None)
    return cast(tuple[str, Any], fn(timeout_s=timeout_s)) if callable(fn) else ("", handle.read_line(timeout_s=timeout_s))
def _pop_driver_buffered_line(driver: Any, handle: Any) -> tuple[bool, Any]:
    pop_fn = getattr(driver, "pop_buffered_line", None)
    return cast(tuple[bool, Any], pop_fn(handle)) if callable(pop_fn) else (False, None)
def _call_driver_stream(driver: Any, handle: Any, envelope: Any, ctx: dict[str, Any]) -> Iterator[DecodedChunk] | None:
    method = next((c for n in ("stream_turn", "execute_turn", "run_turn") if callable(c := getattr(driver, n, None))), None)
    out: Iterator[DecodedChunk] | None = None
    if method:
        params = inspect.signature(cast(Any, method)).parameters
        accepts_extra = any(not bool({getattr(p.kind, "name", "")} - {"VAR_KEYWORD"}) for p in params.values())
        kwargs = {k: v for k, v in ctx.items() if any((accepts_extra, bool({k} & set(params))))}
        out = cast(Iterator[DecodedChunk], cast(Any, method)(handle, envelope, **kwargs))
    return out
def teardown_driver_turn(driver: Any, handle: Any, turn_context: Mapping[str, object] | None, timeout_s: float) -> None:
    fn = getattr(driver, "perform_turn_teardown", None)
    if callable(fn):
        params = inspect.signature(cast(Any, fn)).parameters
        if not bool({len(params)} - {0, 1}):
            _ = fn(handle)
        else:
            ok = fn(handle, dict(turn_context if turn_context else {}), timeout_s=timeout_s)
            _fail_if(ok is False, ResidentStreamError("turn teardown failed", code="resident_turn_failed"))
def _run_hook(driver: Any, name: str, args: tuple[Any, ...], timeout_s: float, err_msg: str) -> None:
    fn = getattr(driver, name, None)
    _fail_if(callable(fn) and fn(*args, timeout_s=timeout_s) is False, PreDispatchResidentError(err_msg))
def _send_turn_input(driver: Any, handle: Any, prompt: str, turn_context: dict[str, Any], handshake_s: float) -> None:
    if not handle.generation:
        _run_hook(driver, "run_handshake", (handle,), handshake_s, "protocol_handshake_failed")
    _run_hook(driver, "prepare_turn", (handle, turn_context), handshake_s, "turn_preparation_failed")
    if (scope := TurnWireSessionScope.current()) is not None and scope.spec.mcp_url and bool(getattr(driver, "requires_scoped_mcp_binding", False)) and not verify_binding_receipt(scope.binding_receipt(), mcp_active=True, expected_lease_token=scope.lease_token, expected_gateway_epoch=scope.spec.gateway_epoch):
        raise TurnBindingError("missing_or_stale_turn_binding")
    if (lease := turn_context.get("_exec_lease")) is not None:
        svc = turn_context.get("_exec_service")
        _fail_if(svc is None or not svc.revalidate_lease(lease), PreDispatchResidentError("exec_profile_forbidden", 403))
        _fail_if(lease.phase == "AUTHORIZED" and not lease.mark_possible_effect(), PreDispatchResidentError("exec_lease_revoked", 403))
        _fail_if(lease.phase != "POSSIBLE_EFFECT", PreDispatchResidentError("exec_lease_revoked", 403))
    _ = turn_context.pop("cli_argv", None)
    if cli_argv := getattr(handle, "cli_argv", None):
        turn_context["cli_argv"] = cli_argv
    write_turn_input(handle, driver.encode_turn(prompt, turn_context), turn_context.get("cancel_event"))
def _decode_tagged_line(driver: Any, handle: Any, tagged: Any, turn_ctx: dict[str, Any], timeout_s: float = 10.0) -> tuple[DecodedChunk | None, bool, bool]:
    chunk: DecodedChunk | None = None
    is_term = False
    if not getattr(tagged, "is_stderr", False):
        raw_line = tagged.line if hasattr(tagged, "line") else str(tagged)
        decoded = driver.decode_line(raw_line)
        if decoded:
            _track_fsm_ids(decoded, turn_ctx)
        _fail_if(bool(getattr(decoded, "error", None)), RuntimeError(str(getattr(decoded, "error", None))))
        if decoded and callable(recover := getattr(driver, "recover_truncated_output", None)):
            decoded = cast(DecodedChunk, recover(handle, decoded, turn_ctx, timeout_s=timeout_s))
        if reply := getattr(decoded, "reply_bytes", None):
            handle.write(reply)
        is_term = bool(driver.is_terminal(raw_line, decoded))
        chunk = DecodedChunk(is_terminal=True) if all((is_term, not decoded)) else decoded
        if is_term:
            cast(DecodedChunk, chunk).is_terminal = True
    return chunk, is_term, bool(chunk)
def build_turn_deadlines(cfg: object, ctx: Mapping[str, Any], *, now: float | None = None, environ: Mapping[str, str] | None = None) -> _TurnDeadlines:
    return _resolve_deadlines(cfg, ctx, time.monotonic() if now is None else now, environ=environ)
def _is_useful_chunk(chunk: DecodedChunk | None, is_term: bool) -> bool:  # pyright: ignore[reportUnusedFunction]
    return _useful_activity_kind(chunk, is_term) is not None
def _read_decoded_step(driver: Any, handle: Any, idle_or_dl: float | _TurnDeadlines, turn_ctx: dict[str, Any], opts: PollSliceOptions) -> tuple[DecodedChunk | None, bool, bool]:
    if not isinstance(idle_or_dl, _TurnDeadlines):
        has_buf, buf_tagged = _pop_driver_buffered_line(driver, handle)
        if has_buf:
            return _decode_tagged_line(driver, handle, buf_tagged, turn_ctx, idle_or_dl)
        kind, tagged = read_next_with_poll_slice(_read_next, handle, idle_or_dl, opts)
        _fail_if(kind == TIMEOUT, TurnTimeoutError("resident_turn_timeout"))
        _fail_if(isinstance(tagged, type(None)), ResidentStreamError("resident process ended before the terminal marker", code="upstream_incomplete_stream"))
        return _decode_tagged_line(driver, handle, tagged, turn_ctx, idle_or_dl)
    while True:
        rem = max(0.01, idle_or_dl.next_timeout(opts.now_fn()))
        has_buf, buf_tagged = _pop_driver_buffered_line(driver, handle)
        if has_buf:
            tagged = buf_tagged
        else:
            kind, tagged = read_next_with_poll_slice(_read_next, handle, rem, opts)
            if kind == TIMEOUT:
                _ = idle_or_dl.next_timeout(opts.now_fn())
                continue
        _fail_if(isinstance(tagged, type(None)), ResidentStreamError("resident process ended before the terminal marker", code="upstream_incomplete_stream"))
        chunk, is_term, emit = _decode_tagged_line(driver, handle, tagged, turn_ctx, rem)
        if (activity_kind := _useful_activity_kind(chunk, is_term)) is not None:
            idle_or_dl.record_useful(opts.now_fn(), activity_kind)
        return chunk, is_term, emit
def _build_turn_mcp_context(envelope: Any, ctx: Mapping[str, Any]) -> tuple[McpLoopbackServer | None, McpToolCaptureSession | None, TurnMcpSessionSpec | None]:
    srv, sess, wire, _ = build_or_reuse_turn_mcp_context(envelope, ctx)
    return (srv, sess, wire)
def _unbind_persistent_mcp(handle: Any, seq: int, wait_s: float, registry: Any = None) -> None:
    reg = registry if registry is not None else default_slot_mcp_registry()
    if not reg.unbind_turn(handle, seq, drain_timeout_s=wait_s) and callable(term := getattr(handle, "terminate_gracefully", None)):
        _ = term(grace_s=poisoned_kill_grace_s())
def _resolve_cancel_payload(driver: Any, turn_ctx: Mapping[str, object]) -> bytes | None:
    scope = TurnWireSessionScope.current()
    lease = raw if isinstance(raw := turn_ctx.get("_turn_lease_token"), str) else None
    if scope is not None:
        payload = scope.build_cancel_payload(turn_ctx, lease_token=lease)
        if payload is not None or (lease is not None and lease != scope.lease_token):
            return payload
    return _build_cancel_payload(driver, turn_ctx)
def _drain_after_cancel(driver: Any, handle: Any, turn_ctx: dict[str, Any], wait_s: float) -> None:
    deadline = time.monotonic() + max(0.05, wait_s)
    while time.monotonic() < deadline:
        has_buf, buf_tagged = _pop_driver_buffered_line(driver, handle)
        kind, tagged = ("line", buf_tagged) if has_buf else _read_next(handle, min(0.05, max(0.01, deadline - time.monotonic())))
        if tagged is None and kind != TIMEOUT:
            break
        if kind == TIMEOUT or getattr(tagged, "is_stderr", False):
            continue
        raw_line = tagged.line if hasattr(tagged, "line") else str(tagged)
        decoded = None
        with suppress(Exception):
            decoded = driver.decode_line(raw_line)
        if decoded:
            _track_fsm_ids(decoded, turn_ctx)
        if driver.is_terminal(raw_line, decoded):
            break
def _handle_is_dead(handle: object) -> bool:
    """True only when the handle positively reports its child process is gone."""
    alive_fn = getattr(handle, "is_alive", None)
    if not callable(alive_fn):
        return False
    try:
        return alive_fn() is False
    except Exception:
        return False
def _write_cancel_payload(driver: object, handle: object, turn_ctx: Mapping[str, object]) -> None:
    if _handle_is_dead(handle):
        logger.debug("resident_cancel_skipped_child_dead")
        return
    if payload := _resolve_cancel_payload(driver, turn_ctx):
        try:
            if callable(write_fn := getattr(handle, "write", None)):
                _ = write_fn(payload)
        except Exception as exc:
            level = logging.DEBUG if _handle_is_dead(handle) else logging.WARNING
            logger.log(level, "resident_cancel_write_failed: %s", type(exc).__name__)
def _finish_mcp_capture(driver: Any, handle: Any, turn_ctx: dict[str, Any], srv: McpLoopbackServer, *, cancel: bool = True) -> DecodedChunk:
    srv.wait_for_coalesce()
    if cancel:
        _write_cancel_payload(driver, handle, turn_ctx)
    srv.release()
    if cancel:
        _drain_after_cancel(driver, handle, turn_ctx, srv.cancel_wait_s)
    sess = srv.session
    calls = sess.snapshot_captured_calls() if sess is not None else []
    return DecodedChunk(is_terminal=True, is_tool_stop=True, tool_calls=calls)
def _mcp_timeout_tick(idle_or_dl: float | _TurnDeadlines, last_activity: float, cfg: PollSliceOptions) -> None:
    now = cfg.now_fn()
    if isinstance(idle_or_dl, _TurnDeadlines):
        _ = idle_or_dl.next_timeout(now)
    else:
        _fail_if(now - last_activity >= idle_or_dl, TurnTimeoutError("resident_turn_timeout"))
    if cfg.keepalive is not None and cfg.last_ka_ref is not None and now - cfg.last_ka_ref[0] >= resolve_keepalive_interval_s():
        if cfg.keepalive() is False:
            raise ResidentStreamError("client disconnected during keepalive", code="client_disconnected")
        cfg.last_ka_ref[0] = now
def _keepalive_ref(cfg: PollSliceOptions, now: float) -> list[float] | None:
    if cfg.last_ka_ref is not None:
        if not cfg.last_ka_ref:
            cfg.last_ka_ref.append(now)
        return cfg.last_ka_ref
    return [now] if cfg.keepalive is not None else None
def _stream_with_mcp(driver: Any, handle: Any, turn_ctx: dict[str, Any], stream_cfg: tuple[float | _TurnDeadlines, PollSliceOptions], srv: McpLoopbackServer) -> Iterator[DecodedChunk]:
    idle_or_dl, cfg = stream_cfg
    now_fn = cfg.now_fn
    last_activity, done = now_fn(), False
    last_ka_ref = _keepalive_ref(cfg, last_activity)
    while not done and not srv.captured_event.is_set():
        check_cancel_event(turn_ctx)
        rem_idle = max(0.01, idle_or_dl.next_timeout(now_fn())) if isinstance(idle_or_dl, _TurnDeadlines) else max(0.01, idle_or_dl - (now_fn() - last_activity))
        has_buf, buf_tagged = _pop_driver_buffered_line(driver, handle)
        if has_buf:
            kind, tagged = "line", buf_tagged
        else:
            assert_child_alive(handle)
            kind, tagged = _read_next(handle, min(rem_idle, 0.05))
        if kind == TIMEOUT:
            if srv.captured_event.is_set():
                break
            assert_child_alive(handle)
            _mcp_timeout_tick(idle_or_dl, last_activity, replace(cfg, last_ka_ref=last_ka_ref))
            continue
        if tagged is None:
            if srv.captured_event.is_set():
                break
            raise ResidentStreamError("resident process ended before the terminal marker", code="upstream_incomplete_stream")
        chunk, done, emit = _decode_tagged_line(driver, handle, tagged, turn_ctx, rem_idle)
        if (activity_kind := _useful_activity_kind(chunk, done)) is not None:
            if isinstance(idle_or_dl, _TurnDeadlines):
                idle_or_dl.record_useful(now_fn(), activity_kind)
            else:
                last_activity = now_fn()
        if emit and not (done and srv.captured_event.is_set()):
            yield cast(DecodedChunk, chunk)
    if srv.captured_event.is_set():
        yield _finish_mcp_capture(driver, handle, turn_ctx, srv, cancel=not done)
def _stream_plain(driver: Any, handle: Any, turn_ctx: dict[str, Any], idle_or_dl: float | _TurnDeadlines, **options: Any) -> Iterator[DecodedChunk]:
    cfg = PollSliceOptions(**options)
    def checked_now() -> float:
        check_cancel_event(turn_ctx)
        if (lease := turn_ctx.get("_exec_lease")) is not None:
            svc = turn_ctx.get("_exec_service")
            if lease.cancelled or lease.revoked or svc is None or not svc.revalidate_lease(lease):
                raise ResidentCancelledError("exec_lease_revoked")
        return cfg.now_fn()
    done, last_ka_ref = False, (cfg.last_ka_ref if cfg.last_ka_ref is not None else ([checked_now()] if cfg.keepalive is not None else None))
    while not done:
        _ = checked_now()
        chunk, done, emit = _read_decoded_step(driver, handle, idle_or_dl, turn_ctx, replace(cfg, now_fn=checked_now, last_ka_ref=last_ka_ref))
        _ = checked_now()
        if emit:
            yield cast(DecodedChunk, chunk)
def _driver_protocol(driver: Any) -> str | None:
    proto = getattr(driver, "protocol", None)
    if not isinstance(proto, str):
        proto = getattr(getattr(driver, "capabilities", None), "protocol_name", None)
    return proto if isinstance(proto, str) else None
def _reconciled_chunks(reconciler: TerminalTextReconciler, chunks: Iterator[DecodedChunk]) -> Iterator[DecodedChunk]:
    return (reconciler.apply(chunk) for chunk in chunks)
def stream_driver_turn(driver: Any, handle: Any, envelope: Any, ctx: dict[str, Any], on_dispatched: Callable[[], None]) -> Iterator[DecodedChunk]:
    registry = ctx.get("mcp_registry")
    srv, _sess, wire_spec, persistent_seq = build_or_reuse_turn_mcp_context(envelope, ctx, handle=handle, registry=registry)
    reconciler = TerminalTextReconciler(enabled=should_reconcile_protocol(_driver_protocol(driver)))
    with ExitStack() as stack:
        if srv is not None:
            if persistent_seq is None:
                _ = stack.enter_context(srv)
            else:
                stack.callback(_unbind_persistent_mcp, handle, persistent_seq, srv.cancel_wait_s, registry=registry)
        scope: TurnWireSessionScope | None = stack.enter_context(TurnWireSessionScope.bind(replace(wire_spec, mcp_url=srv.url) if srv is not None else wire_spec)) if wire_spec is not None else None
        custom = _call_driver_stream(driver, handle, envelope, ctx)
        if custom:
            yield from _reconciled_chunks(reconciler, custom)
            return
        raw_ctx = ctx.get("extra_turn_context")
        turn_ctx = cast(dict[str, Any], raw_ctx) if isinstance(raw_ctx, dict) else (dict(cast(Mapping[str, Any], raw_ctx)) if raw_ctx else {})
        if scope is not None:
            turn_ctx.update({"_turn_lease_token": scope.lease_token, "_gateway_epoch": scope.spec.gateway_epoch, "_gateway_kind": scope.spec.gateway_kind})
        if ctx.get("cancel_event") is not None:
            turn_ctx.setdefault("cancel_event", ctx["cancel_event"])
        timeouts = cast(tuple[float, float], ctx.get("timeouts", (30.0, 120.0)))
        dl_or_idle: float | _TurnDeadlines = ctx["deadlines"] if isinstance(ctx.get("deadlines"), _TurnDeadlines) else timeouts[1]
        keepalive = cast(Callable[[], bool], raw_ka) if callable(raw_ka := ctx.get("keepalive")) else None
        last_ka_ref = cast(list[float], raw_ref) if isinstance(raw_ref := ctx.get("last_ka_ref"), list) else None
        prompt_text = str(ctx["prompt"])
        _send_turn_input(driver, handle, prompt_text, turn_ctx, timeouts[0])
        on_dispatched()
        def _open_stream(tctx: dict[str, Any]) -> Iterator[DecodedChunk]:
            return _stream_with_mcp(driver, handle, tctx, (dl_or_idle, PollSliceOptions(keepalive=keepalive, last_ka_ref=last_ka_ref)), srv) if srv is not None else _stream_plain(driver, handle, tctx, dl_or_idle, keepalive=keepalive, last_ka_ref=last_ka_ref)
        stream = stream_with_commentary_continuation(driver, handle, prompt_text, turn_ctx, _open_stream, on_dispatched, write_turn_input) if (read_commentary_mode() == "enforce" and _driver_protocol(driver) == "codex-app-server-v2" and callable(getattr(driver, "encode_turn", None))) else _open_stream(turn_ctx)
        yield from _reconciled_chunks(reconciler, stream)
def cancel_driver_turn(driver: Any, handle: Any, turn_context: Mapping[str, object] | None) -> None:
    _write_cancel_payload(driver, handle, turn_context if turn_context else {})
