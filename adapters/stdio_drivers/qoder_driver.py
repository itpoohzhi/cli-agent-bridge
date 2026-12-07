"""Qoder ACP resident stdio protocol driver."""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, ClassVar, cast

from adapters.stdio_drivers.opencode_driver import OpenCodeAcpDriver, OpenCodeDecodedChunk
from core.stdio_resident.mcp_capture_server import TurnWireSessionScope
from core.stdio_resident.protocol_driver import DecodedChunk, DriverCapabilities
from core.stdio_resident.rpc_drivers import AcpDriver
from core.stdio_resident.usage_extract import extract_qoder_usage

_LOG = logging.getLogger(__name__)
_MAX_CACHED_SESSIONS = 128
_ANON_SESSION_CREDITS_KEY = "__anon__"
_ZERO_CANON_PROFILES = frozenset({"zero-canon", "zerocanon", "zc"})

_QODER_ENV_ALLOWLIST = (
    "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "QODER_PERSONAL_ACCESS_TOKEN", "QODER_CONFIG_DIR",
)
_MODEL_IDS = {
    "qwen4-max": "qmodel_latest",
    "minimax-m4": "mmodel_latest",
    "step-5": "jmodel",
    "jmodel": "jmodel",
    "qmodel_latest": "qmodel_latest",
    "mmodel_latest": "mmodel_latest",
}
_MODEL_EFFORTS = {
    "qmodel_latest": frozenset({"xhigh", "high", "low", "none"}),
    "mmodel_latest": frozenset({"xhigh", "high", "low", "max", "medium"}),
    "jmodel": frozenset({"high", "max", "low", "medium", "none"}),
}


def is_zero_canon_profile(profile: str) -> bool:
    """Return True when the review profile denotes a Zero-Canon (isolated) turn."""
    return profile.strip().lower().replace("_", "-").replace(" ", "-") in _ZERO_CANON_PROFILES


def _select_capture_permission_option(
    parsed: Mapping[str, Any], active_capture_session_id: str | None,
) -> str | None:
    """Select a one-time permission for an authorized tool in the active capture session."""
    scope = TurnWireSessionScope.current()
    if scope is None or not active_capture_session_id or not (
        scope.spec.mcp_url and scope.spec.bearer_token and scope.spec.server_name and scope.spec.allowed_tool_names
    ):
        return None
    params = parsed.get("params")
    if not isinstance(params, dict) or params.get("sessionId") != active_capture_session_id:
        return None
    tool_call = cast(dict[str, Any], params).get("toolCall")
    if not isinstance(tool_call, dict):
        return None
    tool_call = cast(dict[str, Any], tool_call)
    meta = tool_call.get("_meta")
    qoder_meta = meta.get("qoder") if isinstance(meta, dict) else None
    tool_name = qoder_meta.get("toolName") if isinstance(qoder_meta, dict) else None
    if tool_name == "mcp_call":
        raw_input = tool_call.get("rawInput")
        tool_name = raw_input.get("toolName") if isinstance(raw_input, dict) else None
    allowed_names = {f"mcp__{scope.spec.server_name}__{name}" for name in scope.spec.allowed_tool_names}
    if not isinstance(tool_name, str) or tool_name not in allowed_names:
        return None
    options = cast(dict[str, Any], params).get("options")
    if not isinstance(options, list):
        return None
    once_options: list[str] = []
    for option in cast(list[Any], options):
        if not isinstance(option, dict) or ("kind" in option and option["kind"] != "allow_once"):
            continue
        option_id = option.get("optionId")
        if not isinstance(option_id, str) or not option_id:
            continue
        if option_id == "proceed_once":
            return option_id
        if option.get("kind") == "allow_once":
            once_options.append(option_id)
    return once_options[0] if len(once_options) == 1 else None


@dataclass(frozen=True)
class _QoderSessionState:
    """Configured ACP session remembered for one resident process handle."""

    session_id: str
    model_id: str
    mapped_effort: str | None
    eff_cwd: str
    is_zero_canon: bool


class QoderAcpDriver(AcpDriver):
    """Translate Qoder ACP while allowing only the current turn's MCP capture.

    ACP initialization, prompt encoding and update decoding reuse OpenCode.
    Qoder model selection, environment, cancellation and permissions live here.
    """

    _capabilities: ClassVar[DriverCapabilities] = DriverCapabilities(
        protocol_name="qoder-acp",
        supports_soft_cancel=True,
        supports_multi_turn=True,
    )

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__()
        self._acp = OpenCodeAcpDriver(config)
        self._turn_local = threading.local()
        self._sessions: dict[tuple[int, int | None], _QoderSessionState] = {}
        self._session_credits: dict[str, float] = {}
        self._sessions_lock = threading.Lock()

    @property
    def _last_error(self) -> dict[str, Any] | None:
        return getattr(self._turn_local, "error", None)

    @_last_error.setter
    def _last_error(self, value: dict[str, Any] | None) -> None:
        self._turn_local.error = value

    @property
    def _active_capture_session_id(self) -> str | None:
        return getattr(self._turn_local, "capture_session_id", None)

    @_active_capture_session_id.setter
    def _active_capture_session_id(self, value: str | None) -> None:
        self._turn_local.capture_session_id = value

    @property
    def _last_quota(self) -> dict[str, Any] | None:
        return getattr(self._turn_local, "quota", None)

    @_last_quota.setter
    def _last_quota(self, value: dict[str, Any] | None) -> None:
        self._turn_local.quota = value

    @property
    def capabilities(self) -> DriverCapabilities:
        return self._capabilities

    @property
    def active_session_id(self) -> str | None:
        return self._acp.active_session_id

    def build_turn_options(self, base_options: Mapping[str, Any], envelope: Any) -> dict[str, Any]:
        """Add turn context to options while preserving explicit overrides."""
        options = dict(base_options)
        options.setdefault("emulate_tools", bool(getattr(envelope, "emulate_tools", False)))
        options.setdefault("slot_profile", str(getattr(envelope, "slot_profile", "") or ""))
        if options["slot_profile"] == "tools-suppressed":
            options.setdefault("suppress_builtin_tools", True)
        return options

    def slot_profile_key(self, options: Mapping[str, Any]) -> str:
        """Separate processes with enabled and suppressed tools."""
        return "tools-suppressed" if self._should_suppress_builtin_tools(options) else "default"

    @staticmethod
    def _should_suppress_builtin_tools(options: Mapping[str, Any]) -> bool:
        """Prefer explicit settings over automatic suppression during emulation."""
        if "suppress_builtin_tools" in options:
            return bool(options["suppress_builtin_tools"])
        return bool(options.get("emulate_tools"))

    def build_argv(self, base_argv: list[str], options: Mapping[str, Any]) -> list[str]:
        argv = list(base_argv)
        if "--acp" not in argv:
            argv.append("--acp")
        if self._should_suppress_builtin_tools(options):
            return self._with_suppressed_tools(argv)
        return argv

    def build_env(
        self, base_env: Mapping[str, str] | None, turn_sandbox: str | None = None,
    ) -> dict[str, str]:
        source = os.environ if base_env is None else base_env
        env = {key: source[key] for key in _QODER_ENV_ALLOWLIST if key in source}
        if turn_sandbox is not None:
            env["TMPDIR"] = turn_sandbox
        return env

    def build_zero_canon_env(self, base_env: Mapping[str, str], root: str) -> dict[str, str]:
        """Isolated HOME/XDG/QODER_CONFIG_DIR for Zero-Canon judges while keeping token."""
        qoder_dir = Path(root) / ".qoder"
        if qoder_dir.is_symlink():
            raise RuntimeError("zero_canon_dirty_home")
        qoder_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(qoder_dir, 0o700)
        env = self.build_env(base_env, turn_sandbox=root)
        env["HOME"] = root
        env["QODER_CONFIG_DIR"] = os.path.join(root, ".qoder")
        env["QODER_CLI_HOME"] = root
        env["XDG_CONFIG_HOME"] = os.path.join(root, ".config")
        env["XDG_DATA_HOME"] = os.path.join(root, ".local", "share")
        env["XDG_CACHE_HOME"] = os.path.join(root, ".cache")
        env["XDG_STATE_HOME"] = os.path.join(root, ".local", "state")
        env["BRIDGE_ZERO_CANON"] = "1"
        return env

    def build_zero_canon_argv(self, argv: list[str], model: str = "", effort: str = "") -> list[str]:
        """Ensure `qodercli --acp` argv under Zero-Canon."""
        _ = (model, effort)
        return self._with_suppressed_tools(self.build_argv(argv, {}))

    @staticmethod
    def _with_suppressed_tools(argv: list[str]) -> list[str]:
        """Disable built-in tools and MCP without duplicating flags."""
        cleaned: list[str] = []
        skip_value = False
        for item in argv:
            if skip_value:
                skip_value = False
                if not str(item).startswith("--"):
                    continue
            if item == "--tools":
                skip_value = True
                continue
            if str(item).startswith("--tools="):
                continue
            if item == "--strict-mcp-config":
                continue
            cleaned.append(item)
        cleaned.extend(["--tools", "", "--strict-mcp-config"])
        return cleaned

    def handshake_payload(self) -> tuple[int, bytes]:
        return self._acp.handshake_payload()

    def run_handshake(self, handle: Any, timeout_s: float = 10.0) -> bool:
        self._last_error = None
        self._evict_session(handle)
        return self._acp.run_handshake(handle, timeout_s=timeout_s)

    @staticmethod
    def _session_key(handle: Any) -> tuple[int, int | None]:
        return id(handle), getattr(handle, "pid", None)

    def _get_session(self, handle: Any) -> _QoderSessionState | None:
        with self._sessions_lock:
            return self._sessions.get(self._session_key(handle))

    def _evict_session(self, handle: Any) -> None:
        with self._sessions_lock:
            self._sessions.pop(self._session_key(handle), None)

    def _record_turn_credits(self, quota: Mapping[str, Any]) -> float | None:
        raw = quota.get("total_credits")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        total = float(raw)
        if not math.isfinite(total) or total < 0.0:
            return None
        with self._sessions_lock:
            active_sid = self.active_session_id
            sid = active_sid or _ANON_SESSION_CREDITS_KEY
            prev = self._session_credits.get(sid, 0.0)
            delta = round(total - prev, 10) if total >= prev else total
            self._session_credits.pop(sid, None)
            self._session_credits[sid] = total
            if len(self._session_credits) > _MAX_CACHED_SESSIONS:
                protected_sids = {st.session_id for st in self._sessions.values()}
                protected_sids.add(sid)
                if active_sid:
                    protected_sids.add(active_sid)
                while len(self._session_credits) > _MAX_CACHED_SESSIONS:
                    victim = next(
                        (k for k in self._session_credits if k not in protected_sids),
                        None,
                    )
                    if victim is None:
                        break
                    self._session_credits.pop(victim, None)
        return delta

    def _store_session(self, handle: Any, state: _QoderSessionState) -> None:
        key = self._session_key(handle)
        with self._sessions_lock:
            self._sessions.pop(key, None)
            self._sessions[key] = state
            while len(self._sessions) > _MAX_CACHED_SESSIONS:
                self._sessions.pop(next(iter(self._sessions)))

    @staticmethod
    def _model_and_effort(model: str, effort: str | None) -> tuple[str, str | None]:
        try:
            model_id = _MODEL_IDS[model]
        except KeyError:
            raise ValueError("unsupported_model") from None
        if effort is None or effort == "":
            return model_id, None
        mapped_effort = "none" if model_id in {"qmodel_latest", "jmodel"} and effort == "off" else effort
        if mapped_effort not in _MODEL_EFFORTS[model_id]:
            raise ValueError("unsupported_reasoning_effort")
        return model_id, mapped_effort

    @staticmethod
    def _parse_frame(line: str | bytes) -> dict[str, Any] | None:
        try:
            parsed = json.loads(line)
        except (ValueError, TypeError, UnicodeDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _write_payload(handle: Any, payload: bytes) -> None:
        writer = getattr(handle, "write", None)
        if writer is None:
            writer = handle.write_line
        writer(payload)

    def _wait_response(
        self, handle: Any, req_id: int, timeout_s: float,
    ) -> dict[str, Any] | None:
        deadline = None if timeout_s <= 0 else time.monotonic() + timeout_s
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            if remaining == 0.0:
                return None
            line_obj = handle.read_line(timeout_s=remaining)
            if line_obj is None:
                return None
            parsed = self._parse_frame(line_obj.line)
            if parsed is None:
                continue
            if parsed.get("method") == "session/request_permission":
                chunk = self.decode_line(line_obj.line)
                if isinstance(chunk, OpenCodeDecodedChunk) and chunk.reply_bytes is not None:
                    self._write_payload(handle, chunk.reply_bytes)
                continue
            if parsed.get("id") == req_id and "method" not in parsed:
                return parsed

    def _rpc(
        self, handle: Any, method: str, params: Mapping[str, Any], timeout_s: float,
    ) -> dict[str, Any] | None:
        req_id = self._acp._allocate_id()
        payload = {
            "jsonrpc": "2.0", "id": req_id, "method": method, "params": dict(params),
        }
        self._write_payload(handle, (json.dumps(payload, ensure_ascii=False) + "\n").encode())
        response = self._wait_response(handle, req_id, timeout_s)
        if response is None:
            self._last_error = {"message": "acp_rpc_timeout", "method": method}
            return None
        if "error" in response:
            self._last_error = {"message": "acp_rpc_error", "method": method, "error": response["error"]}
            return None
        result = response.get("result")
        if not isinstance(result, dict):
            self._last_error = {"message": "invalid_acp_rpc_result", "method": method}
            return None
        return result

    def prepare_turn(
        self, handle: Any, turn_context: Any = None, timeout_s: float = 10.0, *,
        cwd: str | None = None, model: str | None = None, effort: str | None = None,
    ) -> bool:
        self._active_capture_session_id = None
        ctx = dict(turn_context) if isinstance(turn_context, Mapping) else {}
        eff_cwd = str(cwd or ctx.get("cwd") or os.getcwd())
        eff_model = str(model or ctx.get("model") or "qwen4-max")
        eff_effort = effort if effort is not None else ctx.get("effort")
        self._acp._active_session_id = None
        self._acp._active_prompt_id = None
        self._last_error = None
        # Validate before sending any RPC; MiniMax must never receive off/none.
        model_id, mapped_effort = self._model_and_effort(eff_model, eff_effort)
        is_zc = is_zero_canon_profile(str(ctx.get("review_profile") or ""))
        scope = TurnWireSessionScope.current()
        mcp_servers: list[dict[str, Any]] = []
        if scope is not None and scope.spec.mcp_url and scope.spec.bearer_token and scope.spec.server_name:
            spec = scope.spec
            mcp_servers = [{
                "name": spec.server_name, "type": "http", "url": spec.mcp_url,
                "headers": [{"name": "Authorization", "value": f"Bearer {spec.bearer_token}"}],
            }]
        new_thread = bool(ctx.get("new_thread"))
        handle_gen = int(getattr(handle, "generation", 0) or 0)
        state = self._get_session(handle) if not mcp_servers else None
        if (
            state is not None
            and handle_gen > 0
            and not is_zc
            and not state.is_zero_canon
            and not new_thread
            and (state.model_id, state.mapped_effort, state.eff_cwd) == (model_id, mapped_effort, eff_cwd)
        ):
            self._acp._active_session_id = state.session_id
            return True
        self._evict_session(handle)
        result = self._rpc(handle, "session/new", {"cwd": eff_cwd, "mcpServers": mcp_servers}, timeout_s)
        if result is None:
            return False
        session_id = result.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            self._last_error = {"message": "missing_acp_session_id", "method": "session/new"}
            return False
        if self._rpc(
            handle, "session/set_model", {"sessionId": session_id, "modelId": model_id}, timeout_s,
        ) is None:
            return False
        if mapped_effort is not None:
            if self._rpc(
                handle,
                "session/set_config_option",
                {"sessionId": session_id, "configId": "reasoning_effort", "value": mapped_effort},
                timeout_s,
            ) is None:
                return False
        # Cache only configured sessions without ephemeral MCP or Zero-Canon.
        if not is_zc and not mcp_servers:
            self._store_session(
                handle,
                _QoderSessionState(
                    session_id=session_id,
                    model_id=model_id,
                    mapped_effort=mapped_effort,
                    eff_cwd=eff_cwd,
                    is_zero_canon=is_zc,
                ),
            )
        self._acp._active_session_id = session_id
        if mcp_servers and scope is not None:
            self._active_capture_session_id = session_id
            scope.register_cancel_builder(lambda _ctx, sid=session_id: self._build_cancel_payload_for(sid))
        return True

    def encode_turn(self, prompt: str, turn_context: Mapping[str, Any] | None = None) -> bytes:
        return self._acp.encode_turn(prompt, turn_context)

    def is_terminal(self, raw_line: str, decoded: DecodedChunk | None) -> bool:
        return self._acp.is_terminal(raw_line, decoded)

    def is_tool_stop(self, raw_line: str, decoded: DecodedChunk | None) -> bool:
        return self._acp.is_tool_stop(raw_line, decoded)

    def decode_line(self, line: str | bytes) -> DecodedChunk | None:
        parsed = self._parse_frame(line)
        if parsed is not None and parsed.get("method") == "session/request_permission":
            # Deny built-in and foreign tools regardless of the offered options.
            reply = None
            if "id" in parsed:
                option_id = _select_capture_permission_option(parsed, self._active_capture_session_id)
                outcome = (
                    {"outcome": "selected", "optionId": option_id}
                    if option_id is not None else {"outcome": "cancelled"}
                )
                reply = (json.dumps({
                    "jsonrpc": "2.0", "id": parsed["id"],
                    "result": {"outcome": outcome},
                }, ensure_ascii=False) + "\n").encode()
            return OpenCodeDecodedChunk(reply_bytes=reply)
        chunk = self._acp.decode_line(line)
        if parsed is not None and chunk is not None:
            q_usage = extract_qoder_usage(parsed)
            if q_usage is not None:
                chunk.usage = q_usage
            result = parsed.get("result")
            if isinstance(result, dict):
                meta = result.get("_meta")
                if isinstance(meta, dict) and isinstance(meta.get("quota"), dict):
                    self._last_quota = dict(meta["quota"])
                    turn_credits = self._record_turn_credits(self._last_quota)
                    if turn_credits is not None:
                        chunk.total_credits = turn_credits
                        if chunk.usage is not None:
                            chunk.usage = replace(chunk.usage, total_credits=turn_credits)
                    _LOG.debug("qoder quota total_credits=%s", self._last_quota.get("total_credits"))
        return chunk

    def build_cancel_payload(self, request_id: str | int | None = None) -> bytes:
        session_id = self.active_session_id
        if session_id is None:
            return b""
        return self._build_cancel_payload_for(session_id)

    @staticmethod
    def _build_cancel_payload_for(session_id: str) -> bytes:
        """Build cancellation without consulting mutable active-session state."""
        return (json.dumps({
            "jsonrpc": "2.0", "method": "session/cancel",
            "params": {"sessionId": session_id},
        }, ensure_ascii=False) + "\n").encode()
