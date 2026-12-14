"""Direct bounded completion probes; no hub routing, redirects, or retries."""
# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import time
from threading import Event, Thread
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from core.gopro_credentials import load_gopro_credentials
from core.gopro_token_manager import GigaChatTokenManager, resolve_ca_file
from core.gopro_transport import build_outbound_headers
from core.passthrough_autonomy import resolve_target_model
from core.passthrough_headers import outbound_headers as passthrough_headers
from core.sq_probe_contract import ProbeTarget, ProbeUnavailable, resolve_probe_model
from core.sq_probe_http import build_probe_session_id, completed_probe_response

_AUTH_FIELDS = ("api_key", "api_key_env", "api_key_ref")


class _ProbeSession:
    """Bounded single-probe HTTP wire with deadline and cancellation watcher."""

    def __init__(
        self,
        conn: http.client.HTTPConnection,
        target: ProbeTarget,
        cancel_event: Event,
        timeout_s: float,
    ) -> None:
        self.conn: http.client.HTTPConnection = conn
        self.target: ProbeTarget = target
        self.cancel_event: Event = cancel_event
        self.stop: Event = Event()
        self.end: float = time.monotonic() + timeout_s
        self.wire_socket: socket.socket | None = None
        self.watcher: Thread = Thread(
            target=self._watch, name="sq-probe-http-cancel", daemon=True
        )

    def abort(self) -> None:
        sock = self.wire_socket or self.conn.sock
        if sock is not None:
            try:
                _ = sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.conn.close()

    def _watch(self) -> None:
        while not self.stop.wait(
            min(self.target.cleanup_s, max(0.0, self.end - time.monotonic()))
        ):
            if (
                self.target.cancel_event.is_set()
                or self.cancel_event.is_set()
                or time.monotonic() >= self.end
            ):
                self.abort()
                return

    def _read_auth_body(self, response: http.client.HTTPResponse) -> str:
        try:
            body = response.read(self.target.response_max_bytes + 1)
        except (http.client.HTTPException, OSError):
            self.target.check_cancelled()
            if self.cancel_event.is_set():
                raise ProbeUnavailable("probe_binding_removed") from None
            return ""
        if len(body) > self.target.response_max_bytes:
            return ""
        return body.decode("utf-8", errors="replace")

    def exchange(
        self, route: str, data: bytes, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], str]:
        self.target.check_cancelled()
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("probe_deadline")
        self.conn.timeout = remaining
        if self.conn.sock is not None:
            _ = self.conn.sock.settimeout(remaining)
        self.conn.request("POST", route, data, {**headers, "Connection": "close"})
        self.wire_socket = self.conn.sock
        response = self.conn.getresponse()
        try:
            response_headers = dict(response.getheaders())
            if response.status in (401, 403):
                text = self._read_auth_body(response)
            else:
                body = response.read(self.target.response_max_bytes + 1)
                if len(body) > self.target.response_max_bytes:
                    raise OSError("probe_response_too_large")
                text = body.decode("utf-8")
            self.target.check_cancelled()
            if self.cancel_event.is_set():
                raise ProbeUnavailable("probe_binding_removed")
            return response.status, response_headers, text
        finally:
            response.close()
            self.conn.close()

    def execute_completion(
        self, path: str, raw: bytes, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], str]:
        result = self.exchange(path, raw, headers)
        self.target.check_cancelled()
        if self.cancel_event.is_set():
            raise ProbeUnavailable("probe_binding_removed")
        if time.monotonic() >= self.end:
            raise TimeoutError("probe_deadline")
        if 200 <= result[0] < 300 and not completed_probe_response(result[2]):
            raise OSError("probe_incomplete_response")
        return result

    def close(self) -> None:
        self.stop.set()
        self.abort()
        self.watcher.join(self.target.cleanup_s)


def _prepare_probe(
    adapter: Any,
    target: ProbeTarget,
    payload: dict[str, object],
    timeout_s: float,
) -> tuple[http.client.HTTPConnection, str, bytes, tuple[Any, Any, Any] | None]:
    model = resolve_probe_model(adapter, target)
    request: dict[str, object] = {
        **payload,
        "model": resolve_target_model(model, target.pair.model_id),
    }
    if adapter.kind != "gigachat_gopro_openai":
        http_conn = http.client.HTTPConnection(
            adapter._host, adapter._port, timeout=timeout_s
        )
        path = adapter._base_path + "/chat/completions"
        return http_conn, path, json.dumps(request).encode(), None
    limits = adapter._gopro_limits
    credentials = load_gopro_credentials(limits, adapter._allow)
    if not credentials.is_ready() or credentials.base_url != adapter._base_url:
        raise ProbeUnavailable("probe_credentials_unavailable")
    parts = urlsplit(credentials.base_url)
    ca = resolve_ca_file(os.environ.get(limits.ca_file_env), limits)
    https_conn = http.client.HTTPSConnection(
        str(parts.hostname),
        parts.port,
        timeout=timeout_s,
        context=ssl.create_default_context(cafile=ca),
    )
    safe_tokens = model.get("safe_input_tokens", limits.default_safe_input_tokens)
    raw = adapter._build_payload(
        request, request["model"], target.max_tokens, safe_tokens
    )
    return https_conn, adapter._chat_path(), raw, (credentials, limits, ca)


def _gopro_chat_headers(
    session: _ProbeSession, gopro_ctx: tuple[Any, Any, Any]
) -> dict[str, str] | tuple[int, dict[str, str], str]:
    credentials, limits, ca = gopro_ctx
    status, token_headers, token_body = session.exchange(
        limits.token_path,
        b"",
        build_outbound_headers(
            credentials.basic_authorization(),
            limits,
            accept="application/json",
        ),
    )
    if status != 200:
        return status, token_headers, token_body
    token, _ = GigaChatTokenManager(credentials, limits, ca_file=ca)._parse(
        token_body.encode()
    )
    return build_outbound_headers(
        "Bearer " + token,
        limits,
        request_id=str(uuid4()),
        session_id=str(uuid4()),
    )


def _passthrough_chat_headers(adapter: Any, raw: bytes) -> dict[str, str]:
    credential = adapter._upstream_key
    if not credential and any(adapter.config.get(k) for k in _AUTH_FIELDS):
        raise ProbeUnavailable("probe_credentials_unavailable")
    sid = build_probe_session_id()
    probe_headers = {"x-dsh-chat-id": sid, "x-session-id": sid}
    headers = passthrough_headers(
        {}, adapter._upstream_headers(raw, probe_headers), credential
    )
    headers["Content-Type"] = "application/json"
    return headers


def _passthrough_ready(adapter: Any) -> bool:
    """Проверяет endpoint и авторизацию passthrough-адаптера для probe."""
    if adapter.kind != "passthrough" or adapter._uses_responses_api():
        return False
    adapter._configure_endpoint()
    if adapter._port == getattr(adapter.host, "PORT", None):
        return False
    auth_required = any(adapter.config.get(k) for k in _AUTH_FIELDS)
    return not auth_required or bool(adapter._upstream_key)


class ConfiguredHttpProbeSender:
    """Use adapter endpoint/auth contracts with a probe-owned connection."""

    def __init__(self, adapter: Any) -> None:
        self.adapter: Any = adapter
        self.cancel_event: Event = Event()
        self.target: ProbeTarget | None = None

    def close(self) -> None:
        """Registry removal also cancels this binding's active attempt."""
        self.cancel_event.set()
        if target := self.target:
            target.cancel_event.set()

    def ready(self, target: ProbeTarget) -> bool:
        adapter = self.adapter
        if self.cancel_event.is_set() or target.cancel_event.is_set():
            return False
        try:
            _ = resolve_probe_model(adapter, target)
            if adapter.active_count() >= adapter.max_concurrent:
                return False
            if adapter.kind == "gigachat_gopro_openai":
                return bool(adapter.preflight().ok)
            return _passthrough_ready(adapter)
        except Exception:
            return False

    def __call__(
        self, target: ProbeTarget, payload: dict[str, object], timeout_s: float
    ) -> tuple[int, dict[str, str], str]:
        if not self.ready(target):
            raise ProbeUnavailable("probe_http_not_ready")
        self.target = target
        conn, path, raw, gopro_ctx = _prepare_probe(
            self.adapter, target, payload, timeout_s
        )
        session = _ProbeSession(conn, target, self.cancel_event, timeout_s)
        slots = (
            self.adapter._gopro_slots
            if gopro_ctx is not None
            else self.adapter._slots
        )
        if not slots.acquire(blocking=False):
            raise ProbeUnavailable("probe_local_capacity_refused")
        session.watcher.start()
        try:
            if gopro_ctx is not None:
                token_or_headers = _gopro_chat_headers(session, gopro_ctx)
                if isinstance(token_or_headers, tuple):
                    return token_or_headers
                headers = token_or_headers
            else:
                headers = _passthrough_chat_headers(self.adapter, raw)
            return session.execute_completion(path, raw, headers)
        except Exception:
            if time.monotonic() >= session.end:
                raise TimeoutError("probe_deadline") from None
            raise
        finally:
            session.close()
            slots.release()
