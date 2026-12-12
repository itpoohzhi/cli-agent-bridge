"""Хуки телеметрии запросов для HTTP-фасада: миксин обработчика, инжектируемый sink-порт и топология бэкендов."""

from __future__ import annotations

import functools
import json
import math
import os
import re
import sys
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlparse

from core import defaults as D
from core.agy_auth_metadata import get_agy_auth_metadata
from core.codex_auth_metadata import get_codex_auth_metadata
from core.hash_dual_run import apply_hash_telemetry_defaults, begin_hash_mismatch_scope
from core.http_accept import attach_admission_telemetry
from core.runtime_env import env_bool
from core.telemetry_usage import extract_usage, tail_limit
from core.telemetry_util import (
    as_int,
    as_str,
    first_truthy,
    header_value,
    origin_allowed,
)
from core.usage_fields import finalize_event_usage, telemetry_usage_updates

_MODEL_PLACEHOLDERS = {"unknown": None}
_ROLE_RE = re.compile(r"^[a-z0-9-]{1,64}$")
_TRACE_FIELDS: tuple[str, ...] = (
    "turn_id",
    "canon_version",
    "history_digest_prefix",
    "fallback_count",
    "retry_count",
    "hash_mismatch_count",
)


def _resolve_subagent_role(header_role: Any, field_role: Any, sid: Any) -> str | None:
    """Нормализация роли: header -> field -> префикс subagent_id; только ^[a-z0-9-]{1,64}$."""
    sid_prefix = (
        sid.strip().split("-", 1)[0] if isinstance(sid, str) and sid.strip() else None
    )
    for raw in (header_role, field_role, sid_prefix):
        if isinstance(raw, str) and _ROLE_RE.fullmatch(norm := raw.strip().lower()):
            return norm
    return None


def _pair(value: Any) -> tuple[str, str] | None:
    """Пара (outbound_target, egress_proxy) из JSON-значения; None — значение парой не является."""
    try:
        head, tail = value[0], value[1]
    except (TypeError, KeyError, IndexError):
        return None
    return str(head), str(tail)


@functools.lru_cache(maxsize=8)
def _parse_backend_topology(raw: str) -> dict[str, tuple[str, str]]:
    """JSON-карта backend_id -> (outbound_target, egress_proxy); битые значения игнорируются."""
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    items = parsed.items() if isinstance(parsed, dict) else ()
    pairs = ((str(key), _pair(value)) for key, value in items)
    return {key: pair for key, pair in pairs if pair}


def known_model(model: str) -> str | None:
    return _MODEL_PLACEHOLDERS.get(model, model)


def http_error_type(status: int) -> str | None:
    return f"http_{status}" if status >= 400 else None


def telemetry_note(
    handler: Any, nbytes: int | str = 0, chunk: bool = False, first_byte: bool = False
) -> None:
    note = getattr(handler, "_telemetry_note", None)
    if callable(note):
        note(nbytes, chunk=chunk, first_byte=first_byte)


def telemetry_tail(handler: Any, data: bytes) -> None:
    tail = getattr(handler, "_telemetry_tail", None)
    if callable(tail):
        tail(data)


def telemetry_usage(handler: Any, usage: Any) -> None:
    if usage is not None and callable(
        hook := getattr(handler, "_telemetry_usage", None)
    ):
        hook(usage)


def _always_on() -> bool:
    return True


def resolve_backend_topology(
    backends: Any, backend_id: str, route_mode: str
) -> tuple[str, str]:
    env_topo = _parse_backend_topology(
        os.environ.get("BRIDGE_TELEMETRY_BACKEND_TOPOLOGY_JSON", "")
    )
    topology = {**D.BRIDGE_TELEMETRY_BACKEND_TOPOLOGY, **env_topo}
    known = topology.get(backend_id)
    if known:
        return str(known[0]), str(known[1])
    port = (
        getattr(backends.get(backend_id), "_port", None)
        if route_mode == "passthrough"
        else None
    )
    return (f":{port}" if port else f"cli:{backend_id}"), "direct"


def _query_number(qs: dict[str, list[str]], key: str, default: Any, cast: type) -> Any:
    try:
        value = cast(first_truthy(qs.get(key), [str(default)])[-1])
    except ValueError:
        return default
    return value if all((math.isfinite(value), value > 0)) else default


def _auth_mode(auth: str) -> str:
    return (
        "bearer"
        if auth.lower().startswith("bearer ")
        else ("other" if auth else "none")
    )


class TelemetryHooksMixin:
    """Учёт одного запроса: старт, байты/TTFB/чанки, одна идемпотентная запись в стор."""

    # Атрибуты HTTP-обработчика хоста: объявлены для типизации, реализация — в MRO после миксина.
    headers: Any = None
    command: str = ""
    path: str = ""
    client_address: tuple[str, int] = ("", 0)

    _req_started_mono: float | None = None
    _req_queue_ms = 0.0
    _req_ttfb_ms: float | None = None
    _req_stream_chunks = 0
    _req_recorded = False
    _req_bytes = 0
    _req_meta: dict[str, Any] | None = None
    _req_tail = b""
    _req_tracking = False
    # Атрибуты событий скилов: сбрасываются в _telemetry_begin на каждом запросе.
    _req_skill_calls: dict[tuple[int, int], dict[str, Any]] = {}
    _req_skill_response_seen = False
    _req_skill_wire = b""
    _req_skill_wire_overflow = False
    _telemetry_sink: Any = None

    def set_telemetry_sink(self, sink: Any) -> None:
        self._telemetry_sink = sink

    def _send(
        self, code: int, payload: Any, extra_headers: dict[str, str] | None = None
    ) -> None:
        raise NotImplementedError

    def _subagent_id(self) -> str | None:
        return None

    def _telemetry_srv(self) -> Any:
        modules = [sys.modules.get(cls.__module__) for cls in type(self).__mro__]
        try:
            return next(mod for mod in modules if hasattr(mod, "REQUEST_TELEMETRY"))
        except StopIteration:
            raise RuntimeError("telemetry facade module not found") from None

    def _resolve_telemetry_sink(self, srv: Any = None) -> Any:
        if self._telemetry_sink is not None:
            return self._telemetry_sink
        return (srv or self._telemetry_srv()).REQUEST_TELEMETRY

    def _telemetry_begin(self) -> None:
        begin_hash_mismatch_scope()
        self._req_started_mono = time.monotonic()
        self._req_queue_ms, self._req_ttfb_ms = 0.0, None
        self._req_stream_chunks, self._req_bytes, self._req_recorded = 0, 0, False
        self._req_meta = {
            "endpoint": self.path.split("?", 1)[0],
            "route_mode": "rejected",
        }
        self._req_tail = b""
        self._req_skill_calls: dict[tuple[int, int], dict[str, Any]] = {}
        self._req_skill_response_seen = False
        self._req_skill_wire = b""
        self._req_skill_wire_overflow = False
        self._req_tracking = self._tracking()

    def _tracking(self) -> bool:
        try:
            gate = getattr(self._resolve_telemetry_sink(), "is_enabled", _always_on)
        except (AttributeError, RuntimeError):
            return True
        return bool(gate())

    def _telemetry_note(
        self, nbytes: int | str = 0, chunk: bool = False, first_byte: bool = False
    ) -> None:
        """Учёт отданных клиенту байт (str — по UTF-8); TTFB фиксируется по первому chunk/first_byte."""
        started = self._req_started_mono
        if started is None:
            return
        if isinstance(nbytes, str):
            self._telemetry_skill_wire(nbytes.encode("utf-8"))
        self._req_bytes += (
            len(nbytes.encode("utf-8")) if isinstance(nbytes, str) else nbytes
        )
        self._req_stream_chunks += int(chunk)
        if all((any((first_byte, chunk)), self._req_ttfb_ms is None)):
            self._req_ttfb_ms = (time.monotonic() - started) * 1000.0

    def _telemetry_tail(self, data: bytes) -> None:
        """Кольцевой хвост ответа апстрима (tail_limit байт) для разбора usage в passthrough; без буферизации потока."""
        self._telemetry_skill_wire(data)
        if self._req_tracking:
            self._req_tail = (self._req_tail + data)[-tail_limit() :]

    def _telemetry_meta(self, **fields: Any) -> None:
        """Дополнить метаданные запроса; None не затирает уже известное значение."""
        updates = {key: value for key, value in fields.items() if value is not None}
        first_truthy(self._req_meta, default={}).update(updates)

    def _telemetry_meta_request(self, req: Mapping[str, Any]) -> None:
        """Метаданные из тела запроса: режим потока, модель и turn_id."""
        model, role, tid = (
            req.get("model"),
            req.get("subagent_role"),
            req.get("turn_id"),
        )
        self._telemetry_meta(
            stream=bool(req.get("stream")),
            model=model if isinstance(model, str) else None,
            subagent_role=role if isinstance(role, str) else None,
            turn_id=tid if isinstance(tid, str) else None,
            session_id=next(
                (
                    req[k]
                    for k in ("session_id", "chat_id", "conversation_id")
                    if isinstance(req.get(k), str) and req[k]
                ),
                None,
            ),
        )

    def _telemetry_usage(self, usage: dict[str, Any] | None) -> None:
        """Токены из usage-блока ответа бэкенда (input/output/cache_read/reasoning/usage_present)."""
        updates = telemetry_usage_updates(usage)
        if (
            not updates.get("usage_present")
            and (self._req_meta or {}).get("usage_present") is True
        ):
            if "total_credits" in updates:
                self._telemetry_meta(total_credits=updates["total_credits"])
            return
        if updates.get("usage_present") and isinstance(self._req_meta, dict):
            self._req_meta.pop("usage_missing_reason", None)
        self._telemetry_meta(**updates)

    def _skill_events_enabled(self) -> bool:
        return self._req_tracking and env_bool(
            os.environ,
            ("BRIDGE_TELEMETRY_SKILL_EVENTS",),
            D.BRIDGE_TELEMETRY_SKILL_EVENTS,
        )

    def _telemetry_response(self, response: Mapping[str, Any]) -> None:
        """Завершённый ответ общего dispatch-контракта; аргументы в sink не передаются."""
        if not self._skill_events_enabled():
            return
        try:
            self._telemetry_usage(response.get("usage"))
            if isinstance(calls := response.get("tool_calls"), list) and calls:
                self._req_skill_calls.clear()
                self._capture_skill_calls(calls, 0)
                self._req_skill_response_seen = True
        except Exception:  # noqa: BLE001 - необязательная телеметрия
            return

    def _capture_skill_calls(self, calls: Any, choice: int) -> None:
        if not isinstance(calls, list):
            return
        limit = D.get_env_int(
            "BRIDGE_TELEMETRY_SKILL_MAX_CALLS", D.BRIDGE_TELEMETRY_SKILL_MAX_CALLS
        )
        cap = D.get_env_int(
            "BRIDGE_TELEMETRY_SKILL_ARGUMENT_BYTES",
            D.BRIDGE_TELEMETRY_SKILL_ARGUMENT_BYTES,
        )
        for ordinal, call in enumerate(calls):
            if not isinstance(call, dict) or not isinstance(
                fn := call.get("function"), dict
            ):
                continue
            key = (choice, as_int(call.get("index"), ordinal))
            if key not in self._req_skill_calls and len(self._req_skill_calls) >= limit:
                continue
            state = self._req_skill_calls.setdefault(key, {"name": "", "arguments": ""})
            for field in ("name", "arguments"):
                value = fn.get(field)
                if isinstance(value, str):
                    _joined = state[field] + value
                    _enc = _joined.encode("utf-8", "ignore")[: max(0, cap)]
                    state[field] = _enc.decode("utf-8", "ignore")

    def _telemetry_skill_wire(self, data: bytes) -> None:
        if not self._skill_events_enabled():
            return
        try:
            self._consume_skill_wire(data)
        except Exception:  # noqa: BLE001 - разбор ответа не влияет на доставку
            return

    def _consume_skill_wire(self, data: bytes) -> None:
        cap = D.get_env_int(
            "BRIDGE_TELEMETRY_SKILL_FRAME_BYTES", D.BRIDGE_TELEMETRY_SKILL_FRAME_BYTES
        )
        for piece in data.splitlines(keepends=True):
            self._req_skill_wire += piece[: max(0, cap - len(self._req_skill_wire))]
            self._req_skill_wire_overflow |= (
                len(piece) > cap or len(self._req_skill_wire) >= cap
            )
            if not piece.endswith(b"\n"):
                continue
            line, self._req_skill_wire = self._req_skill_wire.strip(), b""
            overflow, self._req_skill_wire_overflow = (
                self._req_skill_wire_overflow,
                False,
            )
            if overflow or not line.startswith(b"data:") or line == b"data: [DONE]":
                continue
            try:
                _payload = json.loads(line[5:])
            except (ValueError, TypeError):
                continue
            self._capture_skill_payload(_payload)

    def _capture_skill_payload(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        self._telemetry_usage(payload.get("usage"))
        for ordinal, choice in enumerate(payload.get("choices") or []):
            if not isinstance(choice, dict):
                continue
            message = choice.get("delta") or choice.get("message") or {}
            if isinstance(message, dict) and not self._req_skill_response_seen:
                self._capture_skill_calls(
                    message.get("tool_calls"), as_int(choice.get("index"), ordinal)
                )

    def _emit_skill_events(self, sink: Any, event: dict[str, Any]) -> None:
        if not self._skill_events_enabled():
            return
        for call in self._req_skill_calls.values():
            name = re.split(r"[./:]|__", call["name"].lower())[-1]
            if name != "skill":
                continue
            skill_id = None
            try:
                args = json.loads(call["arguments"])
                if isinstance(args, dict):
                    skill_id = next(
                        (
                            args[k]
                            for k in ("skill", "skill_name", "name", "skill_id")
                            if isinstance(args.get(k), str) and args[k]
                        ),
                        None,
                    )
            except (ValueError, TypeError):
                pass
            _clean = dict(event)
            for _f in (
                "prompt_tokens", "completion_tokens", "total_tokens",
                "cached_tokens", "reasoning_tokens", "cache_creation_tokens",
                "total_credits", "total_ms", "ttfb_ms", "queue_ms",
                "response_bytes", "stream_chunks", "status_code",
                "error_type", "request_id",
            ):
                _clean[_f] = None
            try:
                sink.record_request(
                    {**_clean, "event_type": "skill/invoked", "skill_id": skill_id}
                )
            except Exception:  # noqa: BLE001 - изоляция каждого события
                continue

    def _telemetry_queue_start(self, backend_id: str) -> float:
        self._telemetry_meta(backend_id=backend_id)
        return time.monotonic()

    def _telemetry_queue_done(self, started: float) -> None:
        self._req_queue_ms = (time.monotonic() - started) * 1000.0

    def _telemetry_gone(self) -> None:
        self._telemetry_meta(status_code=499, error_type="client_disconnected")

    def _telemetry_error(self, err: dict[str, Any] | None) -> None:
        """Ошибка бэкенда/доставки: статус >= 400 (иначе 502) и тип ошибки в метаданные."""
        if not err:
            return
        code = err.get("code")
        status = code if isinstance(code, int) else 502
        self._telemetry_meta(
            status_code=status if status >= 400 else 502, error_type=err.get("type")
        )

    def _telemetry_error_response(self, code: int, payload: Any, body: bytes) -> None:
        """Ответ-ошибка из _send (отказы до маршрутизации тоже попадают в статистику)."""
        if self._skill_events_enabled():
            try:
                self._capture_skill_payload(payload)
            except Exception:  # noqa: BLE001 - необязательная телеметрия
                pass
        error = payload.get("error") if isinstance(payload, dict) else {}
        error_type = error.get("type") if isinstance(error, dict) else None
        if code >= 400:
            self._telemetry_note(len(body))
            self._record_telemetry(status_code=code, error_type=error_type)

    def _telemetry_passthrough_done(self, status: int) -> None:
        """Финал passthrough-маршрута: usage из хвоста ответа, статус и тип ошибки для 4xx/5xx."""
        if self._skill_events_enabled() and not self._req_skill_wire_overflow:
            try:
                self._capture_skill_payload(json.loads(self._req_skill_wire))
            except (ValueError, TypeError):
                pass
        self._telemetry_usage(extract_usage(self._req_tail))
        self._record_telemetry(
            status_code=first_truthy(status, None), error_type=http_error_type(status)
        )

    def _telemetry_serve_get(self) -> None:
        if not origin_allowed(self.headers):
            return self._send(
                403, {"error": {"message": "Forbidden origin", "type": "forbidden"}}
            )
        store = self._resolve_telemetry_sink()
        qs = parse_qs(urlparse(self.path).query)
        payload = store.get_telemetry_payload(
            window_hours=_query_number(qs, "window_hours", 24.0, float),
            limit=_query_number(qs, "limit", store.recent_limit, int),
        )
        payload = attach_admission_telemetry(payload, getattr(self, "server", None))
        self._send(200, payload)

    def _telemetry_srv_optional(self) -> Any:
        try:
            return self._telemetry_srv()
        except RuntimeError:
            if self._telemetry_sink is not None:
                return None
            raise

    def _telemetry_event(self, meta: dict[str, Any], status: int) -> dict[str, Any]:
        srv, headers, address = (
            self._telemetry_srv_optional(),
            self.headers,
            self.client_address,
        )
        backends = getattr(srv, "BACKENDS", {}) if srv is not None else {}
        backend_id, route_mode = (
            as_str(meta.get("backend_id")),
            as_str(meta.get("route_mode")),
        )
        account_id, plan = (
            get_codex_auth_metadata() if backend_id == "codex" else (None, None)
        )
        if backend_id.startswith("agy"):
            account_id, plan = get_agy_auth_metadata(meta, headers)
        target, egress = (
            resolve_backend_topology(backends, backend_id, route_mode)
            if backend_id
            else (None, None)
        )
        auth, usage, trace, sid = (
            as_str(header_value(headers, "Authorization")),
            finalize_event_usage(meta),
            getattr(self, "_trace", None),
            self._subagent_id(),
        )
        role_hdr = (
            srv._bridge_env("SUBAGENT_ROLE_HEADER", "X-Subagent-Role")
            if srv is not None
            else "X-Subagent-Role"
        )
        role = _resolve_subagent_role(
            header_value(headers, role_hdr), meta.get("subagent_role"), sid
        )
        extra = {k: getattr(trace, k, None) for k in _TRACE_FIELDS}
        apply_hash_telemetry_defaults(extra)
        if extra["turn_id"] is None:
            extra["turn_id"] = header_value(headers, "X-Turn-Id")
        return {
            "request_id": trace.request_id if trace else None,
            "client_ip": address[0],
            "client_port": address[1],
            "user_agent": header_value(headers, "User-Agent"),
            "subagent_id": sid,
            "auth_mode": _auth_mode(auth),
            "http_method": self.command,
            "outbound_target": target,
            "egress_proxy": egress,
            "queue_ms": self._req_queue_ms,
            "ttfb_ms": self._req_ttfb_ms,
            "total_ms": (
                time.monotonic() - first_truthy(self._req_started_mono, default=0.0)
            )
            * 1000.0,
            "stream_chunks": self._req_stream_chunks,
            "response_bytes": self._req_bytes,
            "account_id": account_id,
            "plan": plan,
            **extra,
            **meta,
            **usage,
            "subagent_role": role,
            "status_code": status,
            "session_id": next(
                (
                    value
                    for name in (
                        "X-Session-Id",
                        "X-Webaccess-Session-Id",
                        "X-Dsh-Chat-Id",
                    )
                    if (value := header_value(headers, name))
                ),
                meta.get("session_id"),
            ),
        }

    def _record_telemetry(self, client_gone: bool = False, **fields: Any) -> None:
        if all((self._req_started_mono is not None, not self._req_recorded)):
            self._req_recorded = True
            srv = self._telemetry_srv_optional()
            try:
                self._emit_telemetry(srv, client_gone, fields)
            except Exception as err:  # noqa: BLE001 - телеметрия не должна влиять на ответ
                if srv is not None:
                    srv._log(
                        f"telemetry_record_failed err={srv._err_summary(repr(err), 120)!r}"
                    )

    def _emit_telemetry(
        self, srv: Any, client_gone: bool, fields: dict[str, Any]
    ) -> None:
        gone = (
            {"status_code": 499, "error_type": "client_disconnected"}
            if client_gone
            else {}
        )
        meta = {**first_truthy(self._req_meta, default={}), **gone, **fields}
        exc = sys.exc_info()[1]
        status = as_int(
            first_truthy(meta.get("status_code"), getattr(self, "_response_status", 0))
        )
        if all((exc is not None, not meta.get("error_type"))):
            meta["error_type"] = type(exc).__name__
            status = (
                499
                if isinstance(exc, (BrokenPipeError, ConnectionResetError))
                else as_int(first_truthy(status, 500))
            )
        if not status:
            meta["error_type"] = first_truthy(
                meta.get("error_type"), "client_disconnected"
            )
            status = 499
        if self._req_tracking:
            event = self._telemetry_event(meta, status)
            sink = self._resolve_telemetry_sink(srv)
            try:
                sink.record_request(event)
            finally:
                self._emit_skill_events(sink, event)


__all__ = [
    "TelemetryHooksMixin",
    "http_error_type",
    "known_model",
    "resolve_backend_topology",
    "telemetry_note",
    "telemetry_tail",
    "telemetry_usage",
]
