"""Wire Codex app-server v2 protocol state into HTTP Zero-Canon attestation proofs."""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

from core import sse_reasoning_heartbeat as _sse_heartbeat
from core.codex_zero_canon_policy import CodexZeroCanonPolicyError
from core.resident_failover import pre_header_keepalive_allowed, send_json_with_headers, should_defer_sse_headers
from core.stdio_resident.codex_protocol_fsm import ProtocolPhase, ProtocolState
from core.stdio_resident.sse_error_bridge import sanitize_log_text
from core.context_overflow_wire import OVERFLOW_ERROR_CODE
from core.stdio_resident.turn_error_sse import ResidentTurnError, build_turn_error, sanitize_error_message
from core.subbridge_zero_canon import is_zero_canon_profile
from core.zc_admission import TurnProofRecorder, ZeroCanonAdmissionError, evaluate_admission
from core.zero_canon_attestation_http import (
    KIND_EPHEMERAL, ZeroCanonAdmissionProof, ZeroCanonCompletionProof,
    ZeroCanonHttpError, build_attestation_header, emit_turn_headers,
)

StreamWriter = Callable[[str, str], bool]
_CODEX_V2_PROTOCOL: Final[str] = "codex-app-server-v2"
_ATTESTATION_CODE: Final[str] = "zero_canon_attestation_failed"
_COMPLETED_ONLY: Final[frozenset[ProtocolPhase]] = frozenset({ProtocolPhase.COMPLETED})
_ADMITTED_PHASES: Final[frozenset[ProtocolPhase]] = frozenset({ProtocolPhase.TURN_ACTIVE, ProtocolPhase.COMPLETED})


def should_wire_v2_zero_canon(protocol: str, profile: str, handler: object | None) -> bool:
    """Return True when Codex v2 Zero-Canon attestation must be attached to handler."""
    return protocol == _CODEX_V2_PROTOCOL and is_zero_canon_profile(profile) and handler is not None


def _is_usable_state(state: object, phases: frozenset[ProtocolPhase]) -> bool:
    return isinstance(state, ProtocolState) and state.phase in phases and bool(state.turn_id)


def _consume_last_proof(driver: object) -> TurnProofRecorder | None:
    consume = getattr(driver, "consume_last_turn_proof", None)
    if callable(consume):
        rec = consume()
    else:
        rec = getattr(driver, "last_turn_proof", None)
        setattr(driver, "last_turn_proof", None)  # single-use
    return rec if isinstance(rec, TurnProofRecorder) else None


def _select_completed_pair(driver: object) -> tuple[ProtocolState | None, TurnProofRecorder | None]:
    current, last = getattr(driver, "protocol_state", None), getattr(driver, "last_turn_state", None)
    if _is_usable_state(current, _COMPLETED_ONLY):
        rec = getattr(driver, "turn_proof", None)
        return current, rec if isinstance(rec, TurnProofRecorder) else None
    if _is_usable_state(last, _COMPLETED_ONLY):
        return last, _consume_last_proof(driver)
    return None, None


def _proof_from_state(state: ProtocolState | None, recorder: TurnProofRecorder | None, *, model: str, effort: str) -> ZeroCanonAdmissionProof | None:
    if state is None or not state.zero_canon or recorder is None:
        return None
    try:
        evaluate_admission(recorder, state.thread_id, state.turn_id, state.epoch, require_zero_tools=True)
    except ZeroCanonAdmissionError:
        return None
    return ZeroCanonAdmissionProof(model=model, effort=effort, thread_id=(state.thread_id or "").strip(), turn_id=(state.turn_id or "").strip(), execution_kind=KIND_EPHEMERAL, clean_home_verified=recorder.clean_home_verified, handshake_acked=recorder.handshake_acked, requested_model=model, requested_effort=effort)


def build_v2_admission_proof(driver: object, *, model: str, effort: str) -> ZeroCanonAdmissionProof | None:
    """Build verified pre-stream admission proof from the ACTIVE Codex v2 protocol state only."""
    current, rec = getattr(driver, "protocol_state", None), getattr(driver, "turn_proof", None)
    if not _is_usable_state(current, _ADMITTED_PHASES) or not isinstance(rec, TurnProofRecorder):
        return None
    return _proof_from_state(current, rec, model=model, effort=effort)


def build_v2_completion_proof(driver: object, *, model: str, effort: str) -> ZeroCanonCompletionProof | None:
    """Build verified terminal completion proof only after ProtocolPhase.COMPLETED."""
    state, rec = _select_completed_pair(driver)
    adm = _proof_from_state(state, rec, model=model, effort=effort)
    if adm is None or rec is None:
        return None
    return ZeroCanonCompletionProof(admission=adm, terminal_status="completed", tool_events_seen=rec.tool_events_seen, error_code=None)


def wrap_v2_sse_writer(sse_writer: StreamWriter | None, driver: object, handler: object | None, model: str, effort: str) -> StreamWriter | None:
    """Attach verified admission proof before the first SSE event, failing closed if absent."""
    if sse_writer is None or handler is None:
        return sse_writer
    attached = False

    def _wrapped(kind: str, text: str) -> bool:
        nonlocal attached
        if not attached:
            proof = build_v2_admission_proof(driver, model=model, effort=effort)
            if proof is None:
                raise ZeroCanonHttpError(_ATTESTATION_CODE, "missing verified Zero-Canon admission proof", http_status=502)
            setattr(handler, "_zero_canon_admission", proof)
            attached = True
        return sse_writer(kind, text)

    return _wrapped


def record_v2_turn_completion(driver: object, handler: object | None, *, model: str, effort: str, has_sse: bool = False) -> None:
    """Attach verified ProtocolPhase.COMPLETED proof after clean return."""
    _ = has_sse
    if handler is None:
        return
    if (comp := build_v2_completion_proof(driver, model=model, effort=effort)) is not None:
        setattr(handler, "_zero_canon_completion", comp)


def should_defer_zero_canon_sse_headers(handler: object, ctx: Mapping[str, Any]) -> bool:
    """Return True when SSE HTTP 200 headers must wait for Codex Zero-Canon admission."""
    if ctx.get("attached_existing") or str(ctx.get("backend") or "").strip().lower() != "codex":
        return False
    profile = getattr(handler, "_review_profile", None)
    return isinstance(profile, str) and is_zero_canon_profile(profile)


def _clear_attestation_attrs(handler: Any, ctx: Mapping[str, Any] | None = None) -> None:
    for attr in ("_zero_canon_admission", "_zero_canon_completion"):
        if hasattr(handler, attr):
            setattr(handler, attr, None)
    if isinstance(ctx, MutableMapping):
        ctx.pop("zero_canon_admission", None)
        ctx.pop("zero_canon_completion", None)


def _is_attestation_error(exc: BaseException) -> bool:
    if isinstance(exc, ResidentTurnError) and exc.response.code == _ATTESTATION_CODE:
        return True
    return any(isinstance(e, ZeroCanonHttpError) and e.code == _ATTESTATION_CODE for e in (exc, exc.__cause__))


def _error_status_from_mapping(err: Mapping[str, Any]) -> int:
    raw = err.get("code")
    return raw if isinstance(raw, int) and raw >= 400 else 502


@dataclass(slots=True)
class ZeroCanonSseHeaderGate:
    """Cohesive fail-closed controller for deferred Zero-Canon SSE response headers."""

    handler: Any
    ctx: Mapping[str, Any]
    managed_turn: Any
    trace_headers: Sequence[tuple[str, str]]
    pruned: tuple[str, str | None]
    defer_zc_headers: bool
    initial_frame_fn: Callable[[], bool] | None = None
    on_disconnect: Callable[[], None] | None = None
    header_write_failed: bool = False
    failed_closed: bool = False
    defer_routed_headers: bool = False
    _post_dispatch_live: bool = False
    _child_alive_fn: Callable[[], bool] | None = None

    @property
    def _defer_any(self) -> bool:
        return self.defer_zc_headers or self.defer_routed_headers

    @classmethod
    def for_request(cls, handler: Any, ctx: Mapping[str, Any], trace_headers: Sequence[tuple[str, str]] = (), pruned: tuple[str, str | None] = ("", None), *, initial_frame_fn: Callable[[], bool] | None = None) -> ZeroCanonSseHeaderGate:
        """Create a request-scoped SSE header gate."""
        managed = ctx.get("managed_turn") or getattr(handler, "_active_managed_turn", None)
        return cls(handler, ctx, managed, trace_headers, pruned, should_defer_zero_canon_sse_headers(handler, ctx), initial_frame_fn, defer_routed_headers=should_defer_sse_headers(handler, ctx))

    def mark_post_dispatch_live(self, child_alive_fn: Callable[[], bool] | None = None) -> None:
        """Mark the upstream turn as dispatched and record its child liveness probe."""
        self._post_dispatch_live = True
        if child_alive_fn is not None:
            self._child_alive_fn = child_alive_fn

    def _is_post_dispatch_live(self) -> bool:
        tc = self.ctx.get("turn_context")
        return bool(self._post_dispatch_live or getattr(self.handler, "_post_dispatch_live", False) or self.ctx.get("_post_dispatch_live") or (isinstance(tc, Mapping) and tc.get("_post_dispatch_live")))

    def _resolve_child_alive_fn(self) -> Callable[[], bool] | None:
        tc = self.ctx.get("turn_context")
        cands = (self._child_alive_fn, self.ctx.get("_child_alive_fn"), tc.get("_child_alive_fn") if isinstance(tc, Mapping) else None, getattr(self.handler, "_child_alive_fn", None))
        return next((cast("Callable[[], bool]", fn) for fn in cands if callable(fn)), None)

    def _optional_admission(self) -> tuple[Any, str] | None:
        adm = self.ctx.get("zero_canon_admission") or getattr(self.handler, "_zero_canon_admission", None)
        return (adm, "admitted") if adm is not None else None

    def _resolve_verified_proof(self, phase: str) -> tuple[Any, str | None]:
        if phase not in ("admitted", "completed"):
            return None, f"unsupported attestation phase: {phase}"
        is_adm = phase == "admitted"
        proof = self.ctx.get("zero_canon_admission" if is_adm else "zero_canon_completion") or getattr(self.handler, "_zero_canon_admission" if is_adm else "_zero_canon_completion", None)
        if not isinstance(proof, ZeroCanonAdmissionProof if is_adm else ZeroCanonCompletionProof):
            return None, f"missing verified Zero-Canon {'admission' if is_adm else 'completion'} proof"
        try:
            build_attestation_header(proof, phase=phase)
        except CodexZeroCanonPolicyError as exc:
            return None, str(exc)
        return proof, None

    def _fail_closed(self, detail: str) -> bool:
        safe = sanitize_error_message(detail)
        msg = safe if _ATTESTATION_CODE in safe else f"{_ATTESTATION_CODE}: {safe}"
        self.failed_closed, self.handler._response_status = True, 502
        _clear_attestation_attrs(self.handler, self.ctx)
        try:
            self.handler._send(502, {"error": {"message": msg, "type": "upstream_error", "code": _ATTESTATION_CODE}})
        finally:
            self.handler._headers_already_sent = True
        return False

    def _emit_sse_200(self, attestation: tuple[Any, str] | None, *, extra_headers: Sequence[tuple[str, str]] = ()) -> bool:
        h = self.handler
        try:
            h._response_status = 200
            h.send_response(200)
            for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache"), ("X-Accel-Buffering", "no"), *extra_headers):
                h.send_header(k, v)
            emit_turn_headers(h, self.managed_turn, self.trace_headers, self.pruned, attestation=attestation)
            h._headers_already_sent, h.close_connection = True, True
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.header_write_failed = True
            if self.on_disconnect is not None:
                self.on_disconnect()
            return False

    def _emit_initial_frame(self, emit_initial: bool) -> bool:
        return True if (not emit_initial or self.initial_frame_fn is None) else bool(self.initial_frame_fn())

    def ensure_headers(self, *, phase: str = "admitted", emit_initial: bool = True) -> bool:
        """Idempotently validate attestation and emit SSE 200 headers (+ optional initial frame)."""
        if self.failed_closed:
            return False
        if getattr(self.handler, "_headers_already_sent", False):
            return True
        if self.defer_zc_headers:
            proof, err_detail = self._resolve_verified_proof(phase)
            if err_detail is not None:
                return self._fail_closed(err_detail)
            attestation: tuple[Any, str] | None = (proof, phase)
        else:
            attestation = self._optional_admission()
        return self._emit_sse_200(attestation) and self._emit_initial_frame(emit_initial)

    def ensure_initial_headers(self) -> bool:
        """Emit initial SSE headers + role frame immediately unless deferred by Zero-Canon or routing."""
        return True if self._defer_any else self.ensure_headers(phase="admitted", emit_initial=True)

    def ensure_live_headers(self) -> bool:
        """Emit deferred SSE headers on first live chunk, failing closed without admission proof."""
        return self.ensure_headers(phase="admitted", emit_initial=True)

    def allow_keepalive(self, *, heartbeat: bool = False) -> bool:
        """Return False while deferred headers remain unsent, unless pre-header-live flush is safe.

        `heartbeat=True` разрешает тот же pre-header-live флеш для живого reasoning-heartbeat
        (`BRIDGE_SSE_REASONING_HEARTBEAT_ENABLED`, по умолчанию выключен): клиент получает
        настоящую дельту `reasoning_content`, пока Codex ещё думает, а не тишину.
        """
        if self.failed_closed:
            return False
        if not self._defer_any or bool(getattr(self.handler, "_headers_already_sent", False)):
            return True
        allowed = pre_header_keepalive_allowed(self.ctx) or (heartbeat and _sse_heartbeat.heartbeat_enabled())
        if self.defer_zc_headers or not allowed or not self._is_post_dispatch_live():
            return False
        alive_fn = self._resolve_child_alive_fn()
        if alive_fn is None or not alive_fn():
            return False
        return self._emit_sse_200(self._optional_admission(), extra_headers=(("X-Bridge-Keepalive-Mode", "pre-header-live"),))

    def handle_pre_stream_error(self, exc: BaseException, lease: Any, *, log_fn: Callable[[str], None] | None = None) -> bool:
        """Send pre-stream HTTP error JSON when deferred SSE headers were never flushed."""
        if not self._defer_any or self.failed_closed or getattr(self.handler, "_headers_already_sent", False) or getattr(self.handler, "_client_write_dead", False):
            return False
        if _is_attestation_error(exc):
            lease.record_failure(exc)
            if log_fn is not None:
                log_fn(f"sse_pre_stream_error status=502 code={_ATTESTATION_CODE} err={sanitize_log_text(str(exc), extra_code=_ATTESTATION_CODE)!r}")
            self._fail_closed(sanitize_error_message(exc))
            return True
        resp = exc.response if isinstance(exc, ResidentTurnError) else build_turn_error(exc, live_sent=0)
        if resp.code == OVERFLOW_ERROR_CODE:
            discard = getattr(lease, "record_discard", None)
            if callable(discard):
                discard(OVERFLOW_ERROR_CODE)
        else:
            lease.record_failure(exc)
        status = resp.status if resp.status >= 400 else 502
        if log_fn is not None:
            log_fn(f"sse_pre_stream_error status={status} code={resp.code} err={sanitize_log_text(resp.message, extra_code=resp.code)!r}")
        self.failed_closed, self.handler._response_status = True, status
        send_json_with_headers(self.handler, status, resp.body, resp.headers)
        return True

    def finalize_zero_chunk_headers(self, err: Mapping[str, Any] | None = None) -> bool:
        """Finalize deferred headers on 0-chunk turn (using phase=completed proof for Zero-Canon)."""
        if self.failed_closed:
            return False
        if not self._defer_any or getattr(self.handler, "_headers_already_sent", False):
            return True
        if err is not None:
            status = _error_status_from_mapping(err)
            self.handler._response_status = status
            self.handler._send(status, {"error": err})
            return False
        return self.ensure_headers(phase="completed", emit_initial=True)
