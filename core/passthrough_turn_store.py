"""Durable-регистрация passthrough-хода и учёт его исхода (REQ-008/011, AD-005/011, CD-001).

Единственный владелец отображения ``client X-Turn-Id -> qualified turn_id`` (``_records``); регистрация,
снапшот и owner-проверки — только публичные API ``TurnSessionManager`` (retention/TTL остаются у него).
Сюда же вынесены ``passthrough_headers`` и терминальный учёт исхода (``record_outcome``/``flush_terminal``).
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from types import MappingProxyType
from typing import Any

from core.backend_adapter import TurnResult
from core.operation_ledger import durable_retry_ledger_enabled
from core.malformed_tool_policy import build_downstream_retry_headers
from core.passthrough_client_gone import classify_passthrough_client_gone
from core.request_retry_budget import PublicationReservation, PublicationSink, current_ledger_reservation
from core.quarantine_outcome import QuarantineOutcome, apply_outcome, penalty_filter, terminal_outcome
from core.refusal_dispatch_policy import is_sq_outcome_eligible
from core.refusal_policy import quarantine_refusal_view, quarantine_sink_view
from core.route_attempts import BRIDGE_OWNER, RouteRefusal, build_georouter_headers
from core.turn_session_manager import MAX_TURN_TEXT_BYTES

PASSTHROUGH_BACKEND_KIND = "passthrough"
_SSE_DATA = b"data:"
_SSE_DONE = b"[DONE]"
# Заголовки, которые нельзя пересылать upstream при hub-авторизации без собственного ключа.
_HUB_AUTH_HEADERS = frozenset({"authorization", "x-api-key", "x-turn-owner-token"})
_OUTCOME_STATES: Mapping[str, tuple[str, int]] = MappingProxyType({"completed": ("done", 0), "client_gone": ("client_gone", 1), "timeout": ("timeout", 1)})


def passthrough_headers(handler: Any, host: Any, call: Any) -> dict[str, str]:
    """Заголовки upstream-вызова: attribution, hub-auth очистка и маркер единственного retry-владельца."""
    headers = {k: v for k, v in handler.headers.items() if k.lower() != "x-bridge-request-hash"}
    if host.REQUEST_ATTRIBUTION_ENABLED:
        names = {host.REQUEST_ID_HEADER.lower(), host.SUBAGENT_ID_HEADER.lower()}
        headers = {k: v for k, v in headers.items() if k.lower() not in names} | dict(host._trace_headers(handler._trace))
    if call.hub_auth_ok and not getattr(call.adapter, "_upstream_key", None):
        headers = {k: v for k, v in headers.items() if k.lower() not in _HUB_AUTH_HEADERS}
    headers.update({"X-Bridge-No-Retry": "1", **build_georouter_headers({"retry_owner": BRIDGE_OWNER})})
    if durable_retry_ledger_enabled():
        reservation = current_ledger_reservation()
        values = {k.lower(): v for k, v in headers.items()}
        operation_id = reservation.context.operation_id if reservation is not None else values.get('x-bridge-operation-id', '')
        attempt = reservation.decision.attempt if reservation is not None else 1
        downstream = build_downstream_retry_headers(operation_id, attempt)
        names = {key.lower() for key in downstream}
        headers = {k: v for k, v in headers.items() if k.lower() not in names}
        headers.update(downstream)
    return headers


def _canonical_model_and_err(host: Any, sink: Any, model_id: str) -> tuple[str, str]:
    """Разрешает алиас модели и извлекает error_type из sink."""
    fleet = getattr(host, "FLEET", None)
    models = fleet.get("models", {}) if isinstance(fleet, dict) else {}
    found = getattr(host, "_resolve_model_alias", None)
    resolver: Any = found if callable(found) else (lambda mid, _models: (mid,))
    resolved = (resolver(model_id, models) or (model_id,))[0]
    err_fn = getattr(sink, "error_type", None)
    raw = err_fn() if callable(err_fn) else ""
    return str(resolved), (str(raw) if raw else "")


def _penalty_outcome(handler: Any, view: Any, model_id: str, transport: str) -> QuarantineOutcome | None:
    """Исход для штрафного трекера (фильтр — ``penalty_filter``); request_id берётся из trace запроса."""
    rid = str(getattr(getattr(handler, "_trace", None), "request_id", None) or uuid.uuid4().hex)
    return penalty_filter(terminal_outcome(view, model_id=model_id, request_id=rid, transport=transport))


def begin_attempt(handler: Any, attempt: Any) -> None:
    """Старт попытки: отложенный исход предыдущей попытки не должен переживать эту."""
    handler._terminal_pending, handler._transport_attempt = None, attempt


def flush_terminal(route: Any) -> None:
    """Терминальный выход _run_routes: ровно одна запись исхода логического запроса."""
    pending, route.handler._terminal_pending = getattr(route.handler, "_terminal_pending", None), None
    route.handler._transport_attempt = None  # keep-alive handler не должен залипать в deferred-режиме
    if pending is not None:
        apply_outcome(route.host, pending)


def note_attempt_error(route: Any, backend: str, error: Any) -> Any:
    """RouteRefusal не из serve_passthrough (CLI pre-commit, AD-011) -> отложенный исход симметрично."""
    if isinstance(error, RouteRefusal) and is_sq_outcome_eligible(error) and getattr(route.handler, "_terminal_pending", None) is None:
        view = quarantine_refusal_view(error)
        model_id, _ = _canonical_model_and_err(route.host, view, route.model_id)
        route.handler._terminal_pending = _penalty_outcome(route.handler, view, model_id, backend)
    return error


def _release_probe(handler: Any, host: Any, model_id: str, transport: str, reason: str) -> None:
    """AD-003: client_gone/discard снимает probe-лизу владельца запроса."""
    release = getattr(host._PENALTY_TRACKER, "release_probe", None)
    rid = getattr(getattr(handler, "_trace", None), "request_id", None)
    if callable(release) and rid:
        release(model_id, transport, str(rid), reason)


def _record_lease_result(lease: Any, status: int, error_type: str) -> None:
    """Успех lease: 2xx без ошибки и любые 4xx; прочее — отказ lease."""
    ok = (200 <= status < 300 and not error_type) or 400 <= status < 500
    (lease.record_success if ok else lease.record_failure)()


def record_outcome(handler: Any, host: Any, sink: Any, model_id: str, origin: tuple[str, Any] = ("", None)) -> None:
    """Единственная фиксация исхода попытки (origin = transport, RouteRefusal|None): lease сразу, трекер — один терминальный раз."""
    (transport, error), lease = origin, handler._current_lease()
    sink.status = error.status_code if error is not None else sink.status
    model_id, error_type = _canonical_model_and_err(host, sink, model_id)
    discard = host._passthrough_discard_reason(sink.status, error_type)
    gone = classify_passthrough_client_gone(sink)
    if gone.is_gone or discard:
        reason = gone.reason if gone.is_gone else discard
        lease.record_discard(reason)
        _release_probe(handler, host, model_id, transport, reason)
        return
    _record_lease_result(lease, sink.status, error_type)
    view = quarantine_refusal_view(error, error_type) if error is not None else quarantine_sink_view(sink, error_type)
    outcome = _penalty_outcome(handler, view, model_id, transport)
    if outcome is not None and getattr(handler, "_transport_attempt", None) is None:
        apply_outcome(host, outcome)  # вне _run_routes терминальный выход — сама попытка
    elif outcome is not None:
        handler._terminal_pending = outcome


def _delta_text(frame: bytes) -> str:
    """Текст ``choices[0].delta.content`` одного SSE-кадра; не-JSON и служебные кадры дают ''."""
    payload = frame[len(_SSE_DATA):].strip()
    if not payload or payload == _SSE_DONE:
        return ""
    try:
        choices = json.loads(payload).get("choices")
        content = (choices[0].get("delta") or {}).get("content") if isinstance(choices, list) and choices else None
    except (ValueError, AttributeError, IndexError, TypeError):
        return ""
    return content if isinstance(content, str) else ""


class _RecordingSink:
    """Прозрачная обёртка ResponseSink: пишет в клиент как есть и копит текст ответа (ограниченно)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._parts: list[str] = []
        self._tail = b""
        self._size = 0

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self._inner.start(status, headers)

    def write(self, data: bytes) -> None:
        self._inner.write(data)
        lines = (self._tail + data).split(b"\n")
        # Неполная последняя строка ждёт продолжения; её размер ограничен тем же лимитом хода.
        self._tail = lines.pop()[:MAX_TURN_TEXT_BYTES]
        for line in lines:
            if line.startswith(_SSE_DATA):
                self._append(_delta_text(line))

    def _append(self, text: str) -> None:
        room = MAX_TURN_TEXT_BYTES - self._size
        if room <= 0 or not text:
            return
        raw = text.encode("utf-8")[:room]
        self._parts.append(raw.decode("utf-8", errors="ignore"))
        self._size += len(raw)

    def client_gone(self) -> bool:
        return bool(self._inner.client_gone())

    def error_type(self) -> str:
        fn = getattr(self._inner, "error_type", None)
        raw = fn() if callable(fn) else ""
        return str(raw) if raw else ""

    @property
    def content(self) -> str:
        return "".join(self._parts)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __setattr__(self, name: str, value: Any) -> None:
        # Состояние обёртки — приватные поля; публичные (status, presend_*) принадлежат inner.
        if name in {"_inner", "_parts", "_tail", "_size"}:
            object.__setattr__(self, name, value)
        else:
            setattr(self._inner, name, value)


class DuplicateTurnError(Exception):
    """Ход с этим X-Turn-Id уже существует: повторный upstream-вызов запрещён (F-010)."""

    def __init__(self, turn_id: str) -> None:
        super().__init__(turn_id)
        self.turn_id = turn_id


def begin_turn(
    manager: Any, client_turn_id: str, owner_token_hash: str, live_id: str, *, reject_existing: bool = False, **meta: Any
) -> Any:
    """Регистрирует client-ход через ``create_or_attach_turn`` (контракт native-пути, F-51)."""
    turn, existing = manager.create_or_attach_turn(
        model=str(meta.get("model", "")),
        backend=str(meta.get("backend", PASSTHROUGH_BACKEND_KIND)),
        cwd=str(manager.workspace),
        # Уникальный live_id в messages: разные запросы не схлопываются в один turn_key.
        messages=({"role": "system", "content": live_id},),
        owner_token_hash=owner_token_hash,
        requested_turn_id=client_turn_id,
        idle_timeout_s=meta.get("ttl_s"),
        scope_client_turn_id=True,
    )
    if existing and reject_existing:
        raise DuplicateTurnError(str(turn.turn_id))
    return turn


def register_turn(handler: Any, host: Any, client_id: str, live_id: str, model_id: str) -> Any:
    """Регистрация хода для HTTP-пути; при отказе отвечает клиенту 400/403/409 и возвращает None."""
    try:
        owner = host._owner_token_hash(handler)
        return begin_turn(host.TURN_MANAGER, client_id, owner, live_id or client_id, reject_existing=True, model=model_id)
    except PermissionError:
        handler._reject(403, "forbidden", "turn owner mismatch")
    except DuplicateTurnError as exc:
        handler._reject(409, "conflict", f"turn already exists: {exc.turn_id}")
    except ValueError:
        handler._reject(400, "invalid_request", "invalid X-Turn-Id")
    return None


def turn_outcome(sink: Any) -> str:
    """Исход хода для терминального снапшота: client_gone / completed / error."""
    if classify_passthrough_client_gone(sink).is_gone:
        return "client_gone"
    return "completed" if 200 <= sink.status < 300 and not sink.error_type() else "error"


def complete_turn(manager: Any, turn: Any, outcome: str, content: str) -> dict[str, Any]:
    """Терминальный снапшот хода; поздний итог drain/cancel-хода менеджер не воскрешает."""
    state, rc = _OUTCOME_STATES.get(outcome, ("error", 1))
    result = TurnResult(state=state, rc=rc, text=content, err="" if rc == 0 else outcome)
    return manager.complete_turn_from_result(turn, result, backend_kind=turn.backend)


@contextmanager
def turn_lifecycle(manager: Any, turn: Any, sink: Any) -> Iterator[None]:
    """Ровно один терминальный снапшот на любом выходе; исходное исключение не маскируется (F-011)."""
    failed = True
    try:
        yield
        failed = False
    finally:
        if turn is not None:
            _finalize_quietly(manager, turn, sink, failed)


def _finalize_quietly(manager: Any, turn: Any, sink: Any, failed: bool) -> None:
    """complete_turn; при уже летящем исключении сбой снапшота логируется, а не подменяет его."""
    try:
        outcome = "error" if failed else turn_outcome(sink)
        complete_turn(manager, turn, outcome, str(getattr(sink, "content", "")))
    except Exception:
        if not failed:
            raise
        logging.getLogger(__name__).exception("passthrough turn finalize failed after upstream error")


class PassthroughTurnStore:
    """Владелец ``client X-Turn-Id -> qualified turn_id`` для in-flight passthrough-ходов."""

    def __init__(self, manager: Any, *, ttl_s: float, retention_s: float) -> None:
        if ttl_s <= 0 or retention_s <= 0:
            raise ValueError("ttl_s и retention_s должны быть положительными")
        self._manager = manager
        self._ttl_s = float(ttl_s)
        # Retention — существующее поле менеджера (F-50): вытеснение остаётся в одном месте.
        manager.turn_retention_s = float(retention_s)
        self._lock = threading.Lock()
        self._records: dict[str, str] = {}
        self._turns: dict[str, Any] = {}

    def register(self, client_turn_id: str, owner_token_hash: str, live_id: str) -> str:
        """Создаёт/подключает ход; ValueError — неверный id, PermissionError — чужой владелец."""
        turn = begin_turn(self._manager, client_turn_id, owner_token_hash, live_id, ttl_s=self._ttl_s)
        with self._lock:
            self._records[client_turn_id] = turn.turn_id
            self._turns[client_turn_id] = turn
        return str(turn.turn_id)

    def finalize(self, client_turn_id: str, *, outcome: str, content: str) -> None:
        """Сохраняет терминальный снапшот и снимает запись; неизвестный id — no-op."""
        with self._lock:
            turn = self._turns.pop(client_turn_id, None)
            self._records.pop(client_turn_id, None)
        if turn is not None:
            complete_turn(self._manager, turn, outcome, content)

    def snapshot(self) -> Mapping[str, str]:
        """Read-only проекция отображения; внутренний словарь наружу не отдаётся."""
        with self._lock:
            return MappingProxyType(dict(self._records))


class _LedgerPublicationSink:
    """Write-ahead publication sits below request-local SSE buffering."""

    def __init__(self, inner: PublicationSink, reservation: PublicationReservation) -> None:
        self._inner, self._reservation = inner, reservation

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def write(self, data: bytes) -> None:
        if data and self._reservation.active:
            self._reservation.before_publish()
            self._inner.write(data)
            self._reservation.after_publish()
        else:
            self._inner.write(data)


def ledger_publication_sink(sink: Any) -> Any:
    reservation = current_ledger_reservation()
    return _LedgerPublicationSink(sink, reservation) if reservation is not None else sink
