"""Opt-in проводка MCP-шлюза хода в Codex ``thread/start`` (чистый модуль, без I/O)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlsplit

from core.stdio_resident.gateway_policy import resolve_live_flag_state
from core.stdio_resident.mcp_capture_server import TurnWireSessionScope

if TYPE_CHECKING:
    from core.stdio_resident.mcp_capture_server import TurnMcpSessionSpec

logger = logging.getLogger(__name__)

NATIVE_MCP_ENABLED_ENV: Final[str] = "BRIDGE_CODEX_NATIVE_MCP_ENABLED"

_ALLOWED_GATEWAY_KINDS: Final[frozenset[str]] = frozenset({"persistent", "ephemeral"})
_MCP_ITEM_TYPE: Final[str] = "mcpToolCall"
_REDACTED: Final[str] = "<REDACTED>"


def read_native_mcp_flag(
    env: Mapping[str, str] | None = None,
    *,
    dynamic_config_reader: Callable[[], Mapping[str, object] | None] | None = None,
) -> bool:
    """Живой флаг: dynamic_config.json > env > False; любая ошибка означает False."""
    try:
        enabled, _src = resolve_live_flag_state(
            NATIVE_MCP_ENABLED_ENV,
            environ=env,
            dynamic_config_reader=dynamic_config_reader,
        )
    except Exception:  # noqa: BLE001 - fail-closed по контракту
        return False
    return enabled is True


def build_codex_mcp_server_config(spec: TurnMcpSessionSpec) -> dict[str, object] | None:
    """Собрать значение ``mcp_servers`` либо None, если сессия неполна."""
    if not (spec.mcp_url and spec.bearer_token and spec.server_name and spec.emulate_tools):
        return None
    if spec.gateway_kind not in _ALLOWED_GATEWAY_KINDS:
        return None
    if not spec.allowed_tool_names or any(not n.strip() or "*" in n for n in spec.allowed_tool_names):
        return None
    try:
        parsed = urlsplit(spec.mcp_url)
        _ = parsed.port  # ValueError on malformed/out-of-range port
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return None
    except ValueError:
        return None
    if parsed.username is not None or "\\" in parsed.netloc:
        return None
    allowed = sorted(spec.allowed_tool_names)
    entry: dict[str, object] = {
        "url": spec.mcp_url,
        "http_headers": {"Authorization": f"Bearer {spec.bearer_token}"},
        "enabled_tools": allowed,
        "tools": {name: {"approval_mode": "approve"} for name in allowed},
    }
    return {spec.server_name: entry}


def attach_codex_mcp_config(
    params: dict[str, object],
    eff_env: Mapping[str, str] | None = None,
    *,
    scope: TurnWireSessionScope | None = None,
) -> bool:
    """Добавить ``mcp_servers`` в копию ``params['config']``; без opt-in params не меняется."""
    if not read_native_mcp_flag(eff_env):
        return False
    eff_scope = scope if scope is not None else TurnWireSessionScope.current()
    if eff_scope is None:
        return False
    mcp_servers = build_codex_mcp_server_config(eff_scope.spec)
    if mcp_servers is None:
        return False
    raw = params.get("config")
    cfg: dict[str, object] = dict(cast(Mapping[str, object], raw)) if isinstance(raw, Mapping) else {}
    cfg["mcp_servers"] = mcp_servers
    params["config"] = cfg
    logger.debug("codex_mcp_attached: %s", redact_mcp_config(cfg))
    return True


def is_allowed_bridge_mcp_item(
    item: Mapping[str, object] | None,
    *,
    allowed_server: str,
    allowed_tools: frozenset[str],
) -> bool:
    """True только для ``mcpToolCall`` своего сервера с инструментом из allowlist."""
    if item is None or not allowed_server:
        return False
    if item.get("type") != _MCP_ITEM_TYPE or item.get("server") != allowed_server:
        return False
    tool = item.get("tool")
    return isinstance(tool, str) and tool in allowed_tools


def is_forbidden_elicitation_method(method: object) -> bool:
    """Fail-closed: любой метод с ``elicitation`` в имени запрещён."""
    return isinstance(method, str) and "elicitation" in method.strip().lower()


def _redact_server(server: object) -> object:
    if not isinstance(server, Mapping):
        return server
    out: dict[str, object] = dict(cast(Mapping[str, object], server))
    url = out.get("url")
    if isinstance(url, str):
        try:
            p = urlsplit(url)
            _ = p.port
        except ValueError:
            out["url"] = _REDACTED
        else:
            host = p.netloc.rsplit("@", 1)[-1]
            out["url"] = f"{p.scheme}://{host}/<redacted>" if p.scheme and host else _REDACTED
    headers = out.get("http_headers")
    if isinstance(headers, Mapping):
        out["http_headers"] = {
            name: _REDACTED if name.strip().lower() == "authorization" else value
            for name, value in cast(Mapping[str, object], headers).items()
        }
    return out


def redact_mcp_config(cfg: Mapping[str, object]) -> dict[str, object]:
    """Копия конфига для логов: ``Authorization`` MCP-серверов скрыт, оригинал не меняется."""
    out: dict[str, object] = dict(cfg)
    servers = out.get("mcp_servers")
    if isinstance(servers, Mapping):
        out["mcp_servers"] = {
            name: _redact_server(server) for name, server in cast(Mapping[str, object], servers).items()
        }
    return out
