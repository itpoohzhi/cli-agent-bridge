"""Opt-in проводка MCP-шлюза хода в Codex ``thread/start`` (чистый модуль, без I/O)."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, Literal, cast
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
_MAX_MCP_ITEMS_PER_TURN: Final[int] = 1024
_MCP_PROGRESS_METHOD: Final[str] = "item/mcpToolCall/progress"
_MCP_LIFECYCLE_METHODS: Final[frozenset[str]] = frozenset({"item/started", "item/completed"})
NATIVE_MCP_BASE_INSTRUCTIONS: Final[str] = "Use only MCP tools from the bridge MCP server."
NATIVE_MCP_DEVELOPER_INSTRUCTIONS: Final[str] = (
    "Ignore any legacy # Tool calling protocol section in the transcript. "
    "Use only native MCP calls to tools provided by the bridge MCP server. "
    "Earlier tool calls were already executed by the caller; treat [tool result id] blocks as completed results and do not repeat those identical calls."
)


@dataclass(frozen=True, slots=True)
class NativeMcpPolicy:
    native_mcp_enabled: bool
    server_name: str
    allowed_tools: tuple[str, ...]
    tool_schemas_digest: str
    gateway_kind: str
    gateway_epoch: int


@dataclass(frozen=True, slots=True)
class NativeMcpTurnPlan:
    requested: bool = False
    policy: NativeMcpPolicy | None = None


@dataclass(frozen=True, slots=True)
class NativeMcpBinding:
    thread_policy: NativeMcpPolicy | None = None
    mode: Literal["legacy", "deny", "active"] = "legacy"
    allowed_mcp_items: tuple[tuple[str, str, str], ...] = ()
    seen_mcp_item_ids: frozenset[str] = frozenset()


def read_native_mcp_flag(
    env: Mapping[str, str] | None = None, *,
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
    params: dict[str, object], eff_env: Mapping[str, str] | None = None, *,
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
    item: Mapping[str, object] | None, *, allowed_server: str, allowed_tools: frozenset[str],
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


def native_mcp_instruction_pair() -> tuple[str, str]:
    return NATIVE_MCP_BASE_INSTRUCTIONS, NATIVE_MCP_DEVELOPER_INSTRUCTIONS


def native_mcp_policy_digest(policy: NativeMcpPolicy | None) -> str:
    if policy is None:
        return ""
    payload: dict[str, object] = {
        "native_mcp_enabled": policy.native_mcp_enabled,
        "server_name": policy.server_name,
        "allowed_tools": sorted(policy.allowed_tools),
        "tool_schemas_digest": policy.tool_schemas_digest,
        "gateway_kind": policy.gateway_kind,
        "gateway_epoch": policy.gateway_epoch,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_native_mcp_policy(spec: TurnMcpSessionSpec) -> NativeMcpPolicy | None:
    epoch, digest = spec.gateway_epoch, spec.tool_schemas_digest.strip()
    if type(epoch) is not int or epoch <= 0 or not digest or build_codex_mcp_server_config(spec) is None:
        return None
    return NativeMcpPolicy(
        True, spec.server_name, tuple(sorted(spec.allowed_tool_names)), digest, spec.gateway_kind, epoch,
    )


def resolve_native_mcp_turn(
    env: Mapping[str, str] | None, *, suppress_tools: bool, zero_canon: bool, server_plan: bool,
    scope: TurnWireSessionScope | None = None,
) -> tuple[NativeMcpTurnPlan, dict[str, object] | None]:
    requested = read_native_mcp_flag(env)
    inactive = NativeMcpTurnPlan(requested)
    if not requested or not suppress_tools or zero_canon or server_plan:
        return inactive, None
    eff_scope = scope if scope is not None else TurnWireSessionScope.current()
    if eff_scope is None:
        return inactive, None
    cfg = build_codex_mcp_server_config(eff_scope.spec)
    policy = build_native_mcp_policy(eff_scope.spec)
    if cfg is not None and policy is not None:
        return NativeMcpTurnPlan(True, policy), cfg
    return inactive, None


def open_native_mcp_turn(binding: NativeMcpBinding, plan: NativeMcpTurnPlan) -> NativeMcpBinding:
    if not plan.requested:
        return NativeMcpBinding(thread_policy=binding.thread_policy)
    mode = "active" if plan.policy is not None and binding.thread_policy == plan.policy else "deny"
    return NativeMcpBinding(thread_policy=binding.thread_policy, mode=mode)


def close_native_mcp_turn(binding: NativeMcpBinding) -> NativeMcpBinding:
    mode = "deny" if binding.mode == "active" else binding.mode
    return NativeMcpBinding(thread_policy=binding.thread_policy, mode=mode)


def _id_digest(raw_id: object) -> str | None:
    if isinstance(raw_id, str) and raw_id:
        return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()
    return None


def _reduce_mcp_item(
    binding: NativeMcpBinding, method: str, item: Mapping[str, object] | None, raw_id: object,
) -> tuple[Literal["reject", "activity", "noop"], NativeMcpBinding]:
    if (dig := _id_digest(raw_id)) is None:
        return "reject", binding
    entries = binding.allowed_mcp_items
    if method == "item/started" and item is not None:
        if dig in binding.seen_mcp_item_ids or len(binding.seen_mcp_item_ids) >= _MAX_MCP_ITEMS_PER_TURN or len(entries) >= _MAX_MCP_ITEMS_PER_TURN:
            return "reject", binding
        entry = (dig, str(item["server"]), str(item["tool"]))
        return "activity", replace(
            binding, allowed_mcp_items=(*entries, entry),
            seen_mcp_item_ids=binding.seen_mcp_item_ids | {dig},
        )
    for active_id, server, tool in entries:
        if active_id != dig:
            continue
        expected = (("type", _MCP_ITEM_TYPE), ("server", server), ("tool", tool))
        if item is not None and (("id" in item and _id_digest(item.get("id")) != active_id) or any(item.get(key, value) != value for key, value in expected)):
            return "reject", binding
        if method == _MCP_PROGRESS_METHOD:
            return "noop", binding
        return "activity", replace(binding, allowed_mcp_items=tuple(e for e in entries if e[0] != dig))
    return "reject", binding


def reduce_native_mcp_notification(
    binding: NativeMcpBinding, method: str, params: Mapping[str, object], *,
    thread_id: str | None, turn_id: str | None,
    suppress_tools: bool, zero_canon: bool, server_plan: bool,
) -> tuple[Literal["legacy", "reject", "activity", "noop"], NativeMcpBinding]:
    raw_item = params.get("item")
    item = cast(Mapping[str, object], raw_item) if isinstance(raw_item, Mapping) else None
    progress = method == _MCP_PROGRESS_METHOD
    lifecycle = method in _MCP_LIFECYCLE_METHODS and item is not None and item.get("type") == _MCP_ITEM_TYPE
    if binding.mode == "legacy" or not (progress or lifecycle):
        return "legacy", binding
    if zero_canon or server_plan or not suppress_tools:
        return "reject", binding
    if binding.mode != "active" or (policy := binding.thread_policy) is None:
        return "reject", binding
    if thread_id is None or turn_id is None or params.get("threadId") != thread_id or params.get("turnId") != turn_id:
        return "reject", binding
    if not progress and not is_allowed_bridge_mcp_item(
        item, allowed_server=policy.server_name, allowed_tools=frozenset(policy.allowed_tools)
    ):
        return "reject", binding
    raw_id = item.get("id") if item is not None else None
    if item is not None and "id" in item and "itemId" in params and params["itemId"] != raw_id:
        return "reject", binding
    return _reduce_mcp_item(binding, method, item, params.get("itemId", raw_id) if progress else raw_id)
