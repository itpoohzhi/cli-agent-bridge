"""Тонкий адаптер корпоративного GoPro: сессия, кодеки и HTTPS-шов."""

from __future__ import annotations
import json
import logging
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Unpack, cast, override

from adapters.passthrough_adapter import (
    PassthroughAdapter, PassthroughLimits, ResponseSink as PassthroughResponseSink,
)
from core.backend_adapter import (
    AllowEntry, BackendAdapter, KindConstraints, PreSendTransientError, Qualification,
)
from core.gopro_codec_history import GoProRequestError
from core.gopro_codec_options import build_gopro_request, resolve_gopro_model
from core.gopro_codec_response import StreamResponseAggregator
from core.gopro_credentials import check_readiness, load_gopro_credentials
from core.gopro_errors import (
    GoProErrorMapping, GoProUpstreamError, openai_error_body,
    openai_error_sse, upstream_invalid_response,
)
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.gopro_premature_length import guard_for_payload, run_guarded_exchange
from core.runtime_env import flag_enabled
from core.gopro_session import SESSION_CLASS_HEADER, GoProSessionError, derive_session
from core.gopro_shared import (
    allow_dict as _allow_dict, mapping as _mapping, positive as _positive,
    report_sink_usage, shared_slots, shared_token_manager,
)
from core.gopro_sse import GoProStreamTranscoder, SSEFrameParser
from core.gopro_transport import GoProTransport
from core.catalog_flags import sidecar_allowlist
from core.passthrough_adapter_runtime import HandleRequestOptions, PassthroughRouteRefusal
from core.provider_manifest import load_manifests
from core.url_origin_policy import host_matches_allowlist, remote_https_origin_valid
_DEFAULTS_PATH = Path(__file__).with_name("gigachat_gopro_defaults.json")


def _defaults() -> Mapping[str, object]:
    return _mapping(cast("object", json.loads(_DEFAULTS_PATH.read_text("utf-8"))))


class GigaChatGoProAdapter(PassthroughAdapter):
    """Passthrough-семейство без loopback-пула и клиентского upstream auth."""
    kind: str = "gigachat_gopro"
    CONSTRAINTS: KindConstraints = KindConstraints(
        remote_https_allowed=True, base_url_allowed=True,
        max_concurrent_max=_positive(_defaults().get("max_concurrent_max")),
    )
    @override
    def __init__(
        self, backend_id: str, config: Mapping[str, object],
        catalog_source: Callable[[], Mapping[str, object]], host: object = None,
    ) -> None:
        BackendAdapter.__init__(self, backend_id, config, catalog_source, host)
        self._gopro_config: Mapping[str, object] = dict(config)
        self._gopro_catalog: Callable[[], Mapping[str, object]] = catalog_source
        base, idle, concurrency, allow, settings = self._resolve_settings(backend_id, config)
        self._gopro_limits: GoProLimits = load_gopro_limits(settings)
        self._validate_settings(base, idle, concurrency, allow)
        assert isinstance(base, str) and isinstance(idle, (int, float))
        self._base_url: str = base
        self._gopro_concurrent: int = concurrency
        self._gopro_slots: threading.Semaphore = shared_slots(self._quota_group_name(), concurrency)
        self._allow: tuple[Mapping[str, object], ...] = tuple(dict(e) for e in allow)
        self._gopro_idle: float = float(idle)
        self._transport: GoProTransport | None = None
        self._transport_lock: threading.RLock = threading.RLock()
        self._limits: PassthroughLimits = replace(
            PassthroughLimits.from_env(), idle_timeout_s=self._gopro_idle,
            total_timeout_s=self._gopro_limits.safety_cap_s,
            stream_safety_cap_s=self._gopro_limits.safety_cap_s,
            max_body_bytes=self._gopro_limits.max_body_bytes,
        )
    def _resolve_settings(
        self, backend_id: str, config: Mapping[str, object]
    ) -> tuple[object, object, int, list[Mapping[str, object]], dict[str, object]]:
        manifests = load_manifests(kinds={k: type(self) for k in ("gigachat_gopro", "gigachat_gopro_openai")}).manifests
        manifest = next((m for m in manifests if m.provider_id == backend_id), None)
        settings = dict(_defaults())
        if manifest is not None:
            if manifest.transport.bridge is None:
                raise ValueError("gopro_bridge_unavailable")
            bridge = manifest.transport.bridge
            self._gopro_config = dict(config) | {"quota_group": manifest.quota_group,
                                               "input_includes_cache": manifest.params.input_includes_cache}
            settings["safety_cap_s"] = bridge.safety_cap_s
            allow: list[Mapping[str, object]] = [_allow_dict(e) for e in manifest.allow_base_url]
            cap = min(manifest.max_concurrent, _positive(config.get("max_concurrent", manifest.max_concurrent)))
            return bridge.base_url, bridge.idle_timeout_s, cap, allow, settings
        settings["safety_cap_s"] = config.get("safety_cap_s")
        entries: object = config.get("allow_base_url")
        if "allow_base_url" not in config:
            sidecar = sidecar_allowlist()
            entries = sidecar.get(backend_id) if sidecar else None
        if not isinstance(entries, (list, tuple)) or not entries:
            raise ValueError("gopro_manifest_unavailable")
        allow = [_allow_dict(e) if isinstance(e, AllowEntry) else _mapping(e) for e in cast("list[object] | tuple[object, ...]", entries)]
        return config.get("base_url"), config.get("idle_timeout_s"), _positive(config.get("max_concurrent")), allow, settings
    def _validate_settings(
        self, base: object, idle: object, concurrency: int, allow: list[Mapping[str, object]]
    ) -> None:
        from urllib.parse import urlsplit
        valid = (
            isinstance(base, str) and remote_https_origin_valid(base)
            and not isinstance(idle, bool) and isinstance(idle, (int, float))
            and float() < idle <= self._gopro_limits.safety_cap_s
            and int() < concurrency <= self._gopro_limits.max_concurrent_max
        )
        if not valid:
            raise ValueError("gopro_configuration_invalid")
        assert isinstance(base, str)
        if urlsplit(base).path.strip("/") or not host_matches_allowlist(base, allow):
            raise ValueError("gopro_origin_denied")
    @override
    def validate_client_token(self, token: str) -> bool:
        del token
        return False
    @override
    def preflight(self) -> Qualification:
        credentials = load_gopro_credentials(self._gopro_limits, self._allow)
        warnings = check_readiness(credentials)
        ready = (
            not warnings and credentials.base_url == self._base_url
            and self._gopro_config.get("base_url") == self._base_url
        )
        return Qualification(ready, "" if ready else "credential_not_ready")
    @override
    def is_healthy(self) -> bool:
        return self.preflight().ok
    def validate_endpoint(self) -> None:
        if not self.preflight().ok:
            raise ValueError("gopro_endpoint_not_ready")
    def _get_transport(self) -> GoProTransport:
        self.validate_endpoint()
        with self._transport_lock:
            if self._transport is None:
                creds = load_gopro_credentials(self._gopro_limits, self._allow)
                self._transport = GoProTransport(
                    creds, self._gopro_limits, self._allow,
                    max_concurrent=self._gopro_concurrent, idle_timeout_s=self._gopro_idle,
                    ca_file=os.environ.get(self._gopro_limits.ca_file_env),
                    slots=self._gopro_slots,
                    token_manager=shared_token_manager(creds, self._gopro_limits),
                )
            return self._transport
    @override
    def active_count(self) -> int:
        return self._transport.active_count() if self._transport is not None else int()
    @override
    def shutdown(self) -> None:
        """Ответами владеет context manager; дочерних процессов и пула нет."""
    def _model(self, body: Mapping[str, object]) -> Mapping[str, object]:
        """Разрешает маршрут адаптера по canonical id или upstream_model."""
        return resolve_gopro_model(self._gopro_catalog(), self.id, str(body.get("model") or ""))
    def _prepare(
        self, body: Mapping[str, object], headers: Mapping[str, str]
    ) -> tuple[str, str, str, str, bytes, bool, GoProStreamTranscoder]:
        model = self._model(body)
        upstream = model.get("upstream_model")
        if not isinstance(upstream, str):
            raise ValueError("gopro_model_unavailable")
        zero_canon = any(
            k.lower() == "x-review-profile" and v.strip().lower() == "zero-canon"
            for k, v in headers.items()
        )
        session = derive_session(
            headers, body, upstream, self._gopro_limits, zero_canon=zero_canon,
            attested=self._gopro_config.get("zero_canon_attested") is not False,
        )
        raw_max, raw_safe = model.get("max_tokens"), model.get("safe_input_tokens")
        max_tokens = _positive(raw_max) if raw_max is not None else self._gopro_limits.default_max_tokens
        safe_in = _positive(raw_safe) if raw_safe is not None else self._gopro_limits.default_safe_input_tokens
        payload = self._build_payload(session.sanitized_body, upstream, max_tokens, safe_in)
        stream = body.get("stream") is True
        raw_opts = body.get("stream_options")
        inc = isinstance(raw_opts, Mapping) and cast("Mapping[str, object]", raw_opts).get("include_usage") is True
        canonical = str(model.get("id") or body.get("model") or "")
        transcoder = GoProStreamTranscoder(
            canonical, include_usage=(not stream) or inc,
            limits=self._gopro_limits, request_id=session.request_id,
            input_includes_cache=self._gopro_config.get("input_includes_cache") is True,
        )
        return session.session_id, session.session_class, session.request_id, canonical, payload, stream, transcoder
    def _chat_path(self) -> str:
        """Выбирает путь протокола из SSOT."""
        return self._gopro_limits.chat_path
    def _build_payload(
        self, sanitized_body: Mapping[str, object], upstream: str, max_tokens: int, safe_in: int,
    ) -> bytes:
        """Делегирует сериализацию чистому кодеку протокола."""
        return build_gopro_request(
            sanitized_body, upstream, max_tokens, self._gopro_limits, safe_input_tokens=safe_in,
        )
    @staticmethod
    def _to_mapping(error: Exception) -> GoProErrorMapping:
        if isinstance(error, PreSendTransientError):
            return GoProErrorMapping(error.status_code or 503, "upstream_unavailable", "server_error",
                                     "GoPro transport unavailable", True, True)
        if isinstance(error, GoProRequestError):
            return GoProErrorMapping(error.status, error.code, "invalid_request_error", "Invalid GoPro request", False, False)
        if isinstance(error, GoProSessionError):
            return GoProErrorMapping(400, "invalid_request", "invalid_request_error", "Invalid GoPro request", False, False)
        if isinstance(error, GoProUpstreamError):
            return error.mapping
        return upstream_invalid_response("gopro_configuration_invalid")
    def _error_mapping(self, error: Exception, *, started: bool, accepts_presend: bool) -> GoProErrorMapping:
        if isinstance(error, PreSendTransientError) and not started and accepts_presend:
            raise error
        mapping = self._to_mapping(error)
        if not started and mapping.failover and accepts_presend and not isinstance(error, PreSendTransientError):
            raise PassthroughRouteRefusal(
                mapping.status_code, (("Content-Type", "application/json"),),
                json.dumps(openai_error_body(mapping)).encode("utf-8"),
            ) from None
        return mapping
    @override
    def _quota_group_name(self) -> str:
        return str(self._gopro_config.get("quota_group") or super()._quota_group_name())
    @override
    def _quota_slots(self) -> int:
        return self._gopro_concurrent
    def _run_exchange(
        self, sink: PassthroughResponseSink, body: Mapping[str, object],
        headers: Mapping[str, str], state: list[object],
    ) -> None:
        enabled = flag_enabled("BRIDGE_GOPRO_PREMATURE_LENGTH_GUARD_ENABLED")
        run_guarded_exchange(
            lambda: self._run_attempt(sink, body, headers, state, enabled=enabled),
            self._gopro_limits.premature_length_max_retries if enabled else int(), sink.client_gone,
            lambda attempt, retries: logging.getLogger(__name__).warning(
                "gopro_premature_length_retry attempt=%s max_retries=%s", attempt, retries),
        )
    def _run_attempt(
        self, sink: PassthroughResponseSink, body: Mapping[str, object],
        headers: Mapping[str, str], state: list[object], *, enabled: bool,
    ) -> bool:
        sid, sclass, rid, canonical, payload, stream, transcoder = self._prepare(body, headers)
        state[1] = sclass
        guard = guard_for_payload(enabled, self._gopro_limits, payload)
        aggregator = StreamResponseAggregator(canonical, request_id=rid)
        ctx = (stream, sclass, SSEFrameParser(), aggregator)
        transport = self._get_transport()
        if sink.client_gone():
            return False
        with self._quota_lease(), transport.open(self._chat_path(), payload, request_id=rid, session_id=sid) as resp:
            for piece in transport.chunks(resp):
                if sink.client_gone():
                    return False
                guard, frames = guard.feed(transcoder.feed(piece))
                self._emit(sink, frames, ctx, state)
            guard, frames = guard.feed(transcoder.close())
            self._emit(sink, frames, ctx, state)
            frames, triggered = guard.finalize(transcoder.usage)
            if triggered and not state[0]:
                return True
            self._emit(sink, frames, ctx, state)
            report_sink_usage(sink, transcoder.usage)
        if not stream:
            raw = json.dumps(aggregator.finish(), ensure_ascii=False).encode("utf-8")
            sink.start(200, [("Content-Type", "application/json"), ("Content-Length", str(len(raw))), (SESSION_CLASS_HEADER, sclass)])
            sink.write(raw)
        return False
    @staticmethod
    def _emit(
        sink: PassthroughResponseSink, frames: list[str],
        ctx: tuple[bool, str, SSEFrameParser, StreamResponseAggregator], state: list[object],
    ) -> None:
        stream, sclass, parser, aggregator = ctx
        for frame in frames:
            if stream:
                if not state[0]:
                    sink.start(200, [("Content-Type", "text/event-stream"), (SESSION_CLASS_HEADER, sclass)])
                    state[0] = True
                sink.write(frame.encode("utf-8"))
            else:
                for event in parser.feed(frame.encode("utf-8")):
                    if event.data != "[DONE]":
                        aggregator.feed(_mapping(cast("object", json.loads(event.data))))
    @override
    def handle(self, **kwargs: Unpack[HandleRequestOptions]) -> None:
        """Всегда получает SSE; nonstream собирается локально."""
        sink = cast("PassthroughResponseSink", kwargs["sink"])
        body = cast("Mapping[str, object]", kwargs["request"])
        state: list[object] = [False, ""]
        try:
            self._run_exchange(sink, body, kwargs["headers"], state)
            return
        except (PreSendTransientError, GoProRequestError, GoProSessionError, GoProUpstreamError, ValueError) as error:
            mapping = self._error_mapping(error, started=bool(state[0]), accepts_presend=sink.accepts_presend_errors)
        if state[0]:
            sink.write(openai_error_sse(mapping).encode("utf-8"))
        else:
            sink.start(mapping.status_code, [("Content-Type", "application/json"), (SESSION_CLASS_HEADER, str(state[1]))])
            sink.write(json.dumps(openai_error_body(mapping)).encode("utf-8"))
