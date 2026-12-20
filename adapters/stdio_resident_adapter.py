"""Тонкий адаптер резидентных stdio-процессов."""
# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import os
import shlex
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from typing import Any, Final, cast, override

from adapters.stdio_resident_delta import (
    execute_stdio_turn,
    format_stream_delta as _format_delta,  # noqa: F401  # pyright: ignore[reportUnusedImport]
    sample_usage_enabled,
    stream_assembled_deltas,
)
from adapters.stdio_resident_runtime import (
    ResidentTrustConfig,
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
from core.exec_profile_resident import prepare_resident_chat, resident_chat_gate
from core.resident_identity import ResidentIdentity
from core.resident_turn_envelope import ResidentExecutionTrust
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_pool import ResidentProcessPool
from core.stdio_resident.protocol_driver import DecodedChunk, StdioProtocolDriver
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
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


AGY_RESIDENT_MAX_SLOTS_ENV: Final[str] = "AGY_RESIDENT_MAX_SLOTS"
AGY_RESIDENT_MAX_RSS_MB_ENV: Final[str] = "AGY_RESIDENT_MAX_RSS_MB"
AGY_RESIDENT_CANARY_SLOTS: Final[int] = 2
AGY_RESIDENT_DEFAULT_RSS_MB: Final[int] = 512


def _positive_env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip().isdecimal():
        return default
    value = int(raw.strip())
    return value if value > 0 else default


def agy_resident_budgets(env: Mapping[str, str] | None = None) -> tuple[int, int]:
    """Бюджеты AGY-resident пула: канареечный старт 2 слота / 512 МБ, ступень задаёт env."""
    environment = os.environ if env is None else env
    return (
        _positive_env_int(environment, AGY_RESIDENT_MAX_SLOTS_ENV, AGY_RESIDENT_CANARY_SLOTS),
        _positive_env_int(environment, AGY_RESIDENT_MAX_RSS_MB_ENV, AGY_RESIDENT_DEFAULT_RSS_MB),
    )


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
        self._config, self._driver = resolve_pool_and_driver(
            self._protocol, driver_config=actual_config
        )
        self._require_auth: bool = parse_require_auth_env()
        self._hmac_secret: bytes = os.urandom(32)
        self._pool: ResidentProcessPool = ResidentProcessPool(self._config)
        self._runtime: ResidentBridgeRuntime = ResidentBridgeRuntime(self._pool, self._driver, self._config)
        self._session_manager: StdioSessionManager = StdioSessionManager(
            self._pool, self._driver
        )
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
        from adapters.stdio_drivers import (
            is_agy_resident_enabled,
            is_codex_app_server_v2_enabled,
            is_opencode_resident_enabled,
            is_resident_enabled,
        )

        protocol = self._sync_protocol()
        checks: dict[str, Callable[[], bool]] = {
            "opencode-acp": is_opencode_resident_enabled,
            "msp-v1": is_resident_enabled,
            "codex-app-server-v2": is_codex_app_server_v2_enabled,
            "agy-stream-json": lambda: is_agy_resident_enabled(os.environ),
        }
        check = checks.get(protocol)
        return check() if check is not None else True

    def _effective_require_auth(self) -> bool:
        return bool(self._require_auth)

    @override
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
        trusted_identity: ResidentIdentity | ResidentExecutionTrust | None = None,
        **_kwargs: Any,
    ) -> Iterator[dict[str, Any]]:
        """Выполняет ход и выдаёт OpenAI-совместимые потоковые дельты."""
        _ = self._sync_protocol()
        data = request_mapping(request)
        prepared = prepare_resident_chat(self, data, ResidentTrustConfig(
            trusted_owner_hash=auth_owner_hash if trusted_owner_hash is None else trusted_owner_hash,
            trusted_identity=trusted_identity, require_auth=self._effective_require_auth(),
            protocol=self._protocol,
        ))
        prepared.extra_turn_context["zero_canon_clean_home"] = self._is_qoder_clean_home_zc(
            prepared.extra_turn_context
        )
        validate_timeout = getattr(self._driver, "validate_timeout", None)
        if callable(validate_timeout):
            _ = validate_timeout(self._options)
        mock_stream = vars(self._session_manager).get("execute_turn_stream")
        with resident_chat_gate(self, prepared):
            try:
                raw_stream: Iterator[DecodedChunk | None] | Any = (
                    mock_stream()
                    if callable(mock_stream)
                    else self._runtime.execute_turn(prepared.envelope, prepared.options)
                )
                with closing(raw_stream):
                    credits_sink = data.get("_turn_credits_sink")
                    yield from stream_assembled_deltas(
                        (chunk for chunk in raw_stream if chunk is not None),
                        usage_enabled=sample_usage_enabled(data),
                        usage_sink=prepared.usage_sink,
                        credits_sink=credits_sink if isinstance(credits_sink, list) else None,
                    )
            except BaseException:
                self._abort_turn(prepared.extra_turn_context)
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
