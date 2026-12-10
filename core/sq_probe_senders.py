"""Direct bounded completion probes; no hub routing, redirects, or retries."""
# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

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
from core.sq_probe_http import completed_probe_response

_AUTH_FIELDS = ("api_key", "api_key_env", "api_key_ref")


class ConfiguredHttpProbeSender:
    """Use adapter endpoint/auth contracts with a probe-owned connection."""

    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter
        self.cancel_event = Event()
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
            resolve_probe_model(adapter, target)
            if adapter.active_count() >= adapter.max_concurrent:
                return False
            if adapter.kind == "gigachat_gopro_openai":
                return bool(adapter.preflight().ok)
            if adapter.kind != "passthrough" or adapter._uses_responses_api():
                return False
            adapter._configure_endpoint()
            if adapter._port == getattr(adapter.host, "PORT", None):
                return False
            auth_required = any(adapter.config.get(k) for k in _AUTH_FIELDS)
            return not auth_required or bool(adapter._upstream_key)
        except Exception:
            return False

    def __call__(
        self, target: ProbeTarget, payload: dict[str, object], timeout_s: float
    ) -> tuple[int, dict[str, str], str]:
        if not self.ready(target):
            raise ProbeUnavailable("probe_http_not_ready")
        self.target = target
        adapter, model = self.adapter, resolve_probe_model(self.adapter, target)
        request = {
            **payload,
            "model": resolve_target_model(model, target.pair.model_id),
        }
        gopro = adapter.kind == "gigachat_gopro_openai"
        credentials = limits = ca = None
        if gopro:
            limits = adapter._gopro_limits
            credentials = load_gopro_credentials(limits, adapter._allow)
            if not credentials.is_ready() or credentials.base_url != adapter._base_url:
                raise ProbeUnavailable("probe_credentials_unavailable")
            parts = urlsplit(credentials.base_url)
            ca = resolve_ca_file(os.environ.get(limits.ca_file_env), limits)
            conn = http.client.HTTPSConnection(
                str(parts.hostname),
                parts.port,
                timeout=timeout_s,
                context=ssl.create_default_context(cafile=ca),
            )
            raw = adapter._build_payload(
                request,
                request["model"],
                target.max_tokens,
                model.get("safe_input_tokens", limits.default_safe_input_tokens),
            )
            path = adapter._chat_path()
        else:
            conn = http.client.HTTPConnection(
                adapter._host, adapter._port, timeout=timeout_s
            )
            path = adapter._base_path + "/chat/completions"
            raw = json.dumps(request).encode()
        stop, end = Event(), time.monotonic() + timeout_s
        wire_socket: socket.socket | None = None

        def abort() -> None:
            sock = wire_socket or conn.sock
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            conn.close()

        def watch() -> None:
            while not stop.wait(
                min(target.cleanup_s, max(0.0, end - time.monotonic()))
            ):
                if (
                    target.cancel_event.is_set()
                    or self.cancel_event.is_set()
                    or time.monotonic() >= end
                ):
                    abort()
                    return

        def exchange(
            route: str, data: bytes, headers: dict[str, str]
        ) -> tuple[int, dict[str, str], str]:
            nonlocal wire_socket
            target.check_cancelled()
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("probe_deadline")
            conn.timeout = remaining
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            conn.request("POST", route, data, {**headers, "Connection": "close"})
            wire_socket = conn.sock
            response = conn.getresponse()
            try:
                body = response.read(target.response_max_bytes + 1)
                if len(body) > target.response_max_bytes:
                    raise OSError("probe_response_too_large")
                headers = dict(response.getheaders())
                return response.status, headers, body.decode("utf-8")
            finally:
                response.close()
                conn.close()

        watcher = Thread(target=watch, name="sq-probe-http-cancel", daemon=True)
        slots = adapter._gopro_slots if gopro else adapter._slots
        if not slots.acquire(blocking=False):
            raise ProbeUnavailable("probe_local_capacity_refused")
        watcher.start()
        try:
            if gopro:
                assert credentials is not None and limits is not None
                status, _, token_body = exchange(
                    limits.token_path,
                    b"",
                    build_outbound_headers(
                        credentials.basic_authorization(),
                        limits,
                        accept="application/json",
                    ),
                )
                if status != 200:
                    return status, {}, ""
                token, _ = GigaChatTokenManager(credentials, limits, ca_file=ca)._parse(
                    token_body.encode()
                )
                headers = build_outbound_headers(
                    "Bearer " + token,
                    limits,
                    request_id=str(uuid4()),
                    session_id=str(uuid4()),
                )
            else:
                credential = adapter._upstream_key
                if not credential and any(adapter.config.get(k) for k in _AUTH_FIELDS):
                    raise ProbeUnavailable("probe_credentials_unavailable")
                headers = passthrough_headers(
                    {}, adapter._upstream_headers(raw, {}), credential
                )
                headers["Content-Type"] = "application/json"
            result = exchange(path, raw, headers)
            target.check_cancelled()
            if self.cancel_event.is_set():
                raise ProbeUnavailable("probe_binding_removed")
            if time.monotonic() >= end:
                raise TimeoutError("probe_deadline")
            if 200 <= result[0] < 300 and not completed_probe_response(result[2]):
                raise OSError("probe_incomplete_response")
            return result
        except Exception:
            if time.monotonic() >= end:
                raise TimeoutError("probe_deadline") from None
            raise
        finally:
            stop.set()
            abort()
            watcher.join(target.cleanup_s)
            slots.release()
