"""Тонкий адаптер резидентных stdio-процессов."""
# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import os
import shlex
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, nullcontext
from functools import partial
from typing import Any, cast, override

from adapters.stdio_drivers.pool_slot_alignment import effective_active_cap
from adapters.stdio_drivers.qoder_admission import GATE
from adapters.stdio_resident_delta import (
    execute_stdio_turn,
    format_stream_delta as _format_delta,  # noqa: F401
    sample_usage_enabled,
    stream_assembled_deltas,
)
from adapters.stdio_resident_runtime import (
    ResidentTrustConfig,
    build_resident_envelope_from_chat,
    extract_adapter_options,
    parse_require_auth_env,
    request_mapping,
    resolve_raw_argv,
)
from core import backend_adapter as _ba
from core.backend_adapter import (
    BackendAdapter,
    BackendModel,
    Capabilities,
    KindConstraints,
    Qualification,
    StreamSink,
    TurnContext,
    TurnResult,
)
from core.resident_identity import ResidentIdentity
from core.stdio_resident.claude_turn_wire import attach_claude_content_blocks
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_pool import ResidentProcessPool
from core.stdio_resident.protocol_driver import StdioProtocolDriver
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime, ResidentTurnOptions
from core.stdio_resident.session_manager import StdioSessionManager

ADAPTER_API = _ba.ADAPTER_API
KIND = "stdio_resident"
_PROTOCOLS = (
    "stream-json", "stream-jsonrpc", "acp", "msp-v1", "opencode-acp", "qoder-acp",
    "claude-stream-json", "codex-app-server", "codex-app-server-v2",
    "agy-stream-json",
)


def _empty_catalog() -> Mapping[str, Any]:
    return {}


def _as_mapping(value: object) -> Mapping[str, Any] | None:
    return cast(Mapping[str, Any], value) if isinstance(value, Mapping) else None


def _resolve_str(data: Mapping[str, Any], fallback: Mapping[str, Any] | None, key: str, default: str) -> str:
    for src in (data, fallback):
        if src is not None:
            val = src.get(key)
            if isinstance(val, str) and val:
                return val
    return default


class StdioResidentAdapter(BackendAdapter):
    uses_resident_identity: bool = True
    """Связывает контракт адаптера с универсальным resident-ядром."""
    CONSTRAINTS: KindConstraints = KindConstraints(
        max_concurrent_max=None,
        pin_required=False,
        base_url_allowed=False,
        api_key_env_allowed=False,
        options_schema={"protocol": _PROTOCOLS, "step_dedup": ("arbiter", "off")},
    )
    kind: str = KIND
    adapter_api: int = ADAPTER_API
    capabilities: Capabilities = Capabilities(sessions=_ba.SESSIONS_RESIDENT, streaming=_ba.STREAMING_NATIVE)

    def __init__(
        self, backend_id: str | Mapping[str, Any] = KIND, provider_config: Mapping[str, Any] | None = None,
        catalog_source: Callable[[], Mapping[str, Any]] | None = None, host: object | None = None,
        *, cli_argv: list[str] | tuple[str, ...] | str | None = None,
    ) -> None:
        if isinstance(backend_id, Mapping):
            actual_config: dict[str, Any] = dict(backend_id)
            actual_id = str(provider_config or KIND) if isinstance(provider_config, str) else KIND
        else:
            actual_id, actual_config = str(backend_id), dict(provider_config or {})
        super().__init__(actual_id, actual_config, catalog_source or _empty_catalog, host)
        self._has_catalog_source: bool = catalog_source is not None
        self._options: dict[str, Any] = extract_adapter_options(actual_config)
        self._driver_config: Mapping[str, Any] = actual_config
        from adapters.stdio_drivers import infer_protocol, resolve_pool_and_driver

        self._protocol: str = infer_protocol(actual_id, actual_config, self._options)
        self._config: StdioPoolConfig
        self._driver: StdioProtocolDriver
        self._config, self._driver = resolve_pool_and_driver(self._protocol, driver_config=actual_config)
        self._require_auth = parse_require_auth_env()
        self._hmac_secret: bytes = os.urandom(32)
        self._pool: ResidentProcessPool = ResidentProcessPool(self._config)
        self._runtime = ResidentBridgeRuntime(self._pool, self._driver, self._config)
        self._session_manager: StdioSessionManager = StdioSessionManager(self._pool, self._driver)
        raw_argv = resolve_raw_argv(cli_argv, self._options, actual_config)
        self._cli_argv: list[str] = self._parse_argv(raw_argv)

    @staticmethod
    def _parse_argv(value: object) -> list[str]:
        if isinstance(value, str):
            return shlex.split(value)
        if isinstance(value, list | tuple):
            return [str(arg) for arg in cast(Sequence[object], value)]
        return []

    def _sync_protocol(self) -> str:
        from adapters.stdio_drivers import infer_protocol, resolve_pool_and_driver

        resolved = infer_protocol(self.id, self.config, self._options)
        if resolved != self._protocol:
            self._protocol = resolved
            _, self._driver = resolve_pool_and_driver(resolved, driver_config=self.config)
            self._runtime = ResidentBridgeRuntime(self._pool, self._driver, self._config)
            self._session_manager = StdioSessionManager(self._pool, self._driver)
        return self._protocol

    def preflight_check(self) -> bool:
        """Сообщает фасаду, разрешён ли resident-путь флагом."""
        if not self._config.enabled:
            return False
        from adapters import stdio_drivers as drivers

        protocol = self._sync_protocol()
        checks: dict[str, Callable[[], bool]] = {
            "opencode-acp": drivers.is_opencode_resident_enabled,
            "msp-v1": drivers.is_resident_enabled,
            "codex-app-server-v2": drivers.is_codex_app_server_v2_enabled,
            "agy-stream-json": lambda: drivers.is_agy_resident_enabled(os.environ),
        }
        check = checks.get(protocol)
        return check() if check is not None else True

    def _effective_require_auth(self) -> bool:
        return bool(self._require_auth)

    def resident_identity_config(self) -> tuple[bytes, str, bool]:
        return (self._hmac_secret, self._protocol, self._effective_require_auth())

    def _is_qoder_clean_home_zc(self, turn_context: Mapping[str, Any]) -> bool:
        return (
            self._protocol == "qoder-acp"
            and bool(turn_context.get("zero_canon"))
            and callable(getattr(self._driver, "build_zero_canon_env", None))
            and callable(getattr(self._driver, "build_zero_canon_argv", None))
        )

    def annotate_zero_canon_out(self, out: dict[str, Any], turn_context: Mapping[str, Any] | None) -> dict[str, Any]:
        if self._is_qoder_clean_home_zc(turn_context or {}):
            out["zero_canon_clean_home"] = True
        else:
            _ = out.pop("zero_canon_clean_home", None)
        return out

    def _abort_turn(self, turn_context: dict[str, Any]) -> None:
        """Mark the turn failed and evict the in-flight session (idempotent)."""
        if turn_context.get("_abort_done"):
            return
        turn_context["_abort_done"] = True
        turn_context["_turn_ok"] = False
        abort_fn = getattr(self._driver, "abort_turn", None)
        if callable(abort_fn):
            try:
                _ = abort_fn(turn_context)
            except Exception:  # noqa: BLE001 - never mask the original error
                pass

    def execute_chat(
        self,
        request: dict[str, Any] | Any,
        *,
        trusted_owner_hash: Any = None,
        auth_owner_hash: Any = None,
        trusted_identity: ResidentIdentity | None = None,
        **_kwargs: Any,
    ) -> Iterator[dict[str, Any]]:
        """Выполняет ход и выдаёт OpenAI-совместимые потоковые дельты."""
        _ = self._sync_protocol()
        data = request_mapping(request)
        trusted = auth_owner_hash if trusted_owner_hash is None else trusted_owner_hash
        require_auth = self._effective_require_auth()
        envelope, _raw_prompt = build_resident_envelope_from_chat(
            self.id, data, self._hmac_secret,
            ResidentTrustConfig(trusted_owner_hash=trusted, trusted_identity=trusted_identity,
                                require_auth=require_auth, protocol=self._protocol),
        )
        validate_timeout = getattr(self._driver, "validate_timeout", None)
        if callable(validate_timeout):
            _ = validate_timeout(self._options)
        raw_context = _as_mapping(data.get("turn_context"))
        extra_turn_context = attach_claude_content_blocks(self._protocol, data, envelope, dict(raw_context) if raw_context else {})
        identity = envelope.identity
        is_ephemeral = bool(identity.ephemeral)
        extra_turn_context["ephemeral"] = is_ephemeral
        extra_turn_context["zero_canon"] = is_ephemeral or bool(getattr(identity, "zero_canon", False))
        extra_turn_context["zero_canon_clean_home"] = self._is_qoder_clean_home_zc(extra_turn_context)
        extra_turn_context["principal_hash"] = identity.principal_hash
        extra_turn_context["conversation_key"] = "" if is_ephemeral else identity.scoped_session_id
        extra_turn_context["_full_prompt_fallback"] = _raw_prompt
        raw_cap = self._config.max_turn_output_bytes
        cap = max(1024, int(raw_cap if raw_cap else 4194304))
        options = ResidentTurnOptions(
            argv_builder=partial(self._build_argv, envelope), cancel_event=data.get("_cancel_event"),
            require_auth=require_auth, extra_turn_context=extra_turn_context,
            max_output_bytes=cap if envelope.emulate_tools else None,
            terminal_validator=data.get("_terminal_validator"), keepalive=data.get("_keepalive"),
        )
        raw_sink = data.get("_turn_usage_sink")
        usage_sink = raw_sink if isinstance(raw_sink, list) else None
        mock_stream = vars(self._session_manager).get("execute_turn_stream")
        active_cap = effective_active_cap(self._protocol, self._driver_config)
        gate = nullcontext() if active_cap is None or callable(mock_stream) else GATE.permit(
            self._protocol, active_cap, timeout_s=float(self._config.lease_wait_s),
            trace_id=identity.scoped_session_id[:16],
        )
        with gate:
            try:
                raw_stream = mock_stream() if callable(mock_stream) else self._runtime.execute_turn(envelope, options)
                with closing(raw_stream) as stream:
                    try:
                        yield from stream_assembled_deltas(
                            stream, usage_enabled=sample_usage_enabled(data), usage_sink=usage_sink
                        )
                    except BaseException:
                        self._abort_turn(extra_turn_context)
                        raise
            except BaseException:
                self._abort_turn(extra_turn_context)
                raise

    def _build_argv(self, envelope: Any = None) -> list[str]:
        if not self._cli_argv:
            raise ValueError("stdio resident cli argv is not configured")
        opts: Mapping[str, Any] = self._options
        if envelope is not None:
            builder = getattr(self._driver, "build_turn_options", None)
            if callable(builder):
                opts = cast(Mapping[str, Any], builder(self._options, envelope))
        return self._driver.build_argv(self._cli_argv, opts)

    @override
    def get_models(self) -> list[BackendModel]:
        return self._catalog_models() if self._has_catalog_source else []

    @override
    def qualify(self) -> Qualification:
        if not self.preflight_check():
            return Qualification(False, "disabled")
        ok, reason = self._driver.verify_environment()
        return Qualification(ok, reason)

    @override
    def is_healthy(self) -> bool:
        return self.preflight_check()

    @override
    def spawn_session(self, ctx: TurnContext) -> object:
        _ = self._sync_protocol()
        return self._session_manager

    @override
    def execute_turn(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult:
        return execute_stdio_turn(self, self._sync_protocol(), ctx, sse_writer)

    @override
    def close_session(self, sid: str) -> None:
        return None

    @override
    def shutdown(self, timeout_s: float | None = None) -> None:
        """Останавливает все дочерние процессы resident-пула."""
        self._pool.shutdown(timeout_s)
