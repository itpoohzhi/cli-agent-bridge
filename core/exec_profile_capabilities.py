"""Неизменяемые возможности транспортов; имя модели не даёт полномочий."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Final

from core.exec_profile_types import ALLOWED_EXEC_PROFILES, BackendExecCapabilities, ExecutionOwner


def _native(protocol: str, fingerprint: str) -> BackendExecCapabilities:
    return BackendExecCapabilities(
        adapter_kind="stdio_resident",
        protocol=protocol,
        supported_profiles=ALLOWED_EXEC_PROFILES,
        supports_server_native=True,
        supports_client_tools=True,
        translator_id=protocol,
        capability_fingerprint=fingerprint,
    )


def _unsupported(adapter_kind: str, protocol: str) -> BackendExecCapabilities:
    return BackendExecCapabilities(
        adapter_kind=adapter_kind,
        protocol=protocol,
        supported_profiles=frozenset(),
        supports_server_native=False,
        supports_client_tools=True,
        translator_id=None,
        capability_fingerprint=f"unsupported:{adapter_kind}:{protocol}",
    )


def _server_loop_caps(adapter_kind: str, protocol: str) -> BackendExecCapabilities:
    return BackendExecCapabilities(
        adapter_kind=adapter_kind,
        protocol=protocol,
        supported_profiles=ALLOWED_EXEC_PROFILES,
        supports_server_native=True,
        supports_client_tools=True,
        translator_id="exec-server-loop",
        capability_fingerprint=f"server-loop:{adapter_kind}:{protocol}:ro,coder,direct-full",
    )


_NATIVE: Final[tuple[BackendExecCapabilities, ...]] = (
    _native("codex-app-server-v2", "codex-v2:ro,coder,direct-full"),
    _native("claude-stream-json", "claude-stream-json:ro,coder,direct-full"),
)
_CLI_PROTOCOLS: Final[tuple[str, ...]] = (
    "codex-legacy",
    "claude-p-bridge-http",
    "agy",
    "agy-stream-json",
    "muse",
    "msp-v1",
    "qoder-acp",
    "opencode",
    "opencode-acp",
)
_CLI_SERVER_LOOP_PROTOCOLS: Final[frozenset[str]] = frozenset(
    {
        "agy-stream-json",
        "msp-v1",
        "opencode-acp",
        "qoder-acp",
    }
)
_CLI_SERVER_LOOP_KINDS: Final[frozenset[str]] = frozenset({"agy", "stdio_resident"})
_HTTP_PROTOCOLS: Final[tuple[str, ...]] = (
    "http_upstream",
    "openai_compat",
    "neuralwatt",
    "dashscope",
    "gigachat_gopro",
    "gigachat_gopro_openai",
    "cloudru",
    "opencode-go",
    "stepfun-plan",
    "agy",
    "minimax-plan",
)
_UNSUPPORTED: Final[tuple[BackendExecCapabilities, ...]] = (
    *(_unsupported("stdio_resident", protocol) for protocol in _CLI_PROTOCOLS),
    _unsupported("agy", "agy-stream-json"),
    _unsupported("agy", ""),
    *(_unsupported("http_upstream", protocol) for protocol in _HTTP_PROTOCOLS),
    *(_unsupported("openai_compat", protocol) for protocol in _HTTP_PROTOCOLS),
)
_REGISTRY: Final[Mapping[tuple[str, str], BackendExecCapabilities]] = MappingProxyType(
    {(caps.adapter_kind, caps.protocol): caps for caps in (*_NATIVE, *_UNSUPPORTED)}
)
_TRANSLATORS: Final[frozenset[str]] = frozenset(caps.translator_id for caps in _NATIVE if caps.translator_id is not None)


def lookup_backend_capabilities(
    adapter_kind: str,
    protocol: str,
) -> BackendExecCapabilities | None:
    """Ищет точную пару без догадок о модели, алиасах и версии протокола."""
    return _REGISTRY.get((adapter_kind, protocol))


def resolve_route_capabilities(
    route_kind: str,
    protocol: str,
    *,
    stdio_v2_enabled: bool = True,
    server_loop_enabled: bool = False,
    cli_server_loop_enabled: bool = False,
    cli_server_loop_transports: frozenset[str] | tuple[str, ...] = (),
) -> BackendExecCapabilities | None:
    """Принимает фактический adapter kind окончательного маршрута."""
    caps = lookup_backend_capabilities(route_kind, protocol)
    if caps is not None and protocol == "codex-app-server-v2" and not stdio_v2_enabled:
        return replace(
            caps,
            supported_profiles=frozenset(),
            supports_server_native=False,
            translator_id=None,
            capability_fingerprint="codex-v2:disabled",
        )
    if server_loop_enabled and route_kind in ("http_upstream", "openai_compat") and protocol in _HTTP_PROTOCOLS:
        return _server_loop_caps(route_kind, protocol)
    # Декларативный допуск CLI server-loop (по умолчанию выключен, fail-closed).
    if (
        cli_server_loop_enabled
        and route_kind in _CLI_SERVER_LOOP_KINDS
        and protocol in _CLI_SERVER_LOOP_PROTOCOLS
        and protocol in cli_server_loop_transports
    ):
        return _server_loop_caps(route_kind, protocol)
    return caps


def resolve_execution_owner(caps: BackendExecCapabilities | None) -> ExecutionOwner:
    """Определяет единственного владельца исполнения по вычисленным возможностям."""
    if caps is None:
        return "LEGACY"
    if caps.translator_id == "exec-server-loop":
        return "SERVER_LOOP"
    if caps.supports_server_native:
        return "EXISTING_NATIVE"
    return "LEGACY"


def list_registered_translators() -> frozenset[str]:
    """Возвращает только идентификаторы зарегистрированных native-трансляторов."""
    return _TRANSLATORS
