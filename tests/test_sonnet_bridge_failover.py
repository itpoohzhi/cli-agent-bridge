"""L1/L2 contracts: hot sonnet bridge failover, scoped claude-code alias, weights, regressions."""

from __future__ import annotations

import http.client
import json
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from adapters.passthrough_adapter import PassthroughAdapter  # noqa: E402
from core import passthrough_facade as facade  # noqa: E402
from core.backend_adapter import (  # noqa: E402
    ADAPTER_API, BackendAdapter, BackendModel, BackendNotSupported,
    Capabilities, Qualification, StreamSink, TurnContext, TurnResult,
)
from core.route_attempts import AttemptPhase, AttemptState, RouteRefusal  # noqa: E402
from core.route_health_policy import RetryBudgetConfig  # noqa: E402
from core.routing_contract import routes_catalog_hash  # noqa: E402
from core.stdio_resident.turn_error_sse import (  # noqa: E402
    DONE_FRAME, ResidentTurnError, TurnErrorResponse,
)
from tests.transport_wire_support import (  # noqa: E402
    RecordingUpstream, RunningHTTPServer, WireSettings,
)

HUB_KEY = "sonnet-bridge-test-key"
SONNET = "claude-sonnet-5-5"
HAIKU = "claude-haiku-5-5"
BRIDGE = "claude-p-bridge-http"
BRIDGE_KEY = "test-claude-p-bridge-key"
SONNET_HASH = "a3f47ee2ec963cf44b9c4d559858c2e78b28961ee375ddbc07faabf7e9e7402d"
HAIKU_HASH = "62ec7d99822503e8d463871b583316dce26e4856bf9c6f37e351a8887e989af5"
SCOPED_PATHS = (
    "/v1/providers/claude-code/v1/chat/completions",
    "/v1/providers/claude-code/chat/completions",
)


def _resident_error(status: int, code: str, message: str = "resident failed") -> ResidentTurnError:
    body: dict[str, object] = {"error": {"message": message, "type": "upstream_error", "code": code}}
    sse = "data: " + json.dumps(body, ensure_ascii=False) + "\n\n" + DONE_FRAME
    return ResidentTurnError(TurnErrorResponse(status, "upstream_error", code, message, sse, body))


class _FakeClaudeAdapter(BackendAdapter):
    kind, adapter_api = "stdio_resident", ADAPTER_API
    capabilities = Capabilities(sessions="resident", streaming="native")

    def __init__(self, bid: str, cfg: dict[str, Any], cat: Any, on_turn: Callable[[TurnContext, StreamSink | None], TurnResult]) -> None:
        super().__init__(bid, cfg, cat, server)
        self._on_turn = on_turn

    def get_models(self) -> list[BackendModel]: return self._catalog_models()
    def qualify(self) -> Qualification: return Qualification(True, "")
    def is_healthy(self) -> bool: return True
    def spawn_session(self, ctx: TurnContext) -> object: raise BackendNotSupported("none")
    def execute_turn(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult: return self._on_turn(ctx, sse_writer)
    def close_session(self, sid: str) -> None: return None
    def shutdown(self) -> None: return None


class _Registry:
    def __init__(self, adapters: dict[str, BackendAdapter]) -> None: self._map = adapters
    def get(self, bid: str) -> BackendAdapter | None: return self._map.get(bid)
    def adapters(self) -> list[BackendAdapter]: return list(self._map.values())
    def models(self) -> list[tuple[BackendAdapter, BackendModel]]: return [(a, m) for a in self._map.values() for m in a.get_models()]


def _model(mid: str, backend: str, routes: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": mid, "backend": backend, "efforts": ["low", "medium", "high"], "default_effort": "high",
        "context_window": 200000, "max_tokens": 64000, "input": ["text"], "images": {"status": "unsupported", "method": None},
        "routing": {"enabled": True, "algorithm": "weighted-sha256-v1", "catalog_hash": routes_catalog_hash(routes),
                    "legacy_backend": backend, "disabled_backend": "claude-p", "routes": routes},
    }


def _catalog(bridge_url: str, agy_url: str, go_url: str) -> dict[str, Any]:
    sonnet_routes = [
        {"route_id": "claude-p", "backend": "claude-p", "weight": 100, "priority": 10},
        {"route_id": BRIDGE, "backend": BRIDGE, "weight": 0, "priority": 15},
        {"route_id": "agy", "backend": "agy", "weight": 0, "priority": 20},
    ]
    haiku_routes = [
        {"route_id": "claude-p", "backend": "claude-p", "weight": 0, "priority": 10},
        {"route_id": BRIDGE, "backend": BRIDGE, "weight": 0, "priority": 15},
        {"route_id": "opencode-go-claude", "backend": "opencode-go-claude", "weight": 100, "priority": 15},
    ]
    models = {SONNET: _model(SONNET, "claude-p", sonnet_routes), HAIKU: _model(HAIKU, "opencode-go-claude", haiku_routes)}
    backends = {
        "claude-p": {"kind": "stdio_resident", "enabled": True, "owned_by": "claude-p-bridge"},
        BRIDGE: {"kind": "passthrough", "base_url": bridge_url, "api_key_env": "CLAUDE_P_BRIDGE_KEY", "enabled": True, "max_concurrent": 2, "owned_by": "claude-p-bridge"},
        "agy": {"kind": "passthrough", "base_url": agy_url, "enabled": True, "max_concurrent": 1, "owned_by": "agy-bridge"},
        "opencode-go-claude": {"kind": "passthrough", "base_url": go_url, "enabled": True, "max_concurrent": 2, "owned_by": "opencode-go-claude"},
    }
    return {"schema": 3, "models": models, "order": [SONNET, HAIKU], "backends": backends,
            "backend_order": list(backends), "image_limits": {"max_body_bytes": WireSettings().max_body_bytes}}


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {
        "BRIDGE_TRANSPORT_ROUTING_ENABLED": "true", "BRIDGE_TRANSPORT_TEST_SEED_ENABLED": "false",
        "BRIDGE_ROUTING_WEIGHTS_ENABLED": "false", "BRIDGE_NONSTREAM_VIA_STREAM_ENABLED": "false",
        "BRIDGE_CONNECTION_POOLING_ENABLED": "false", "BRIDGE_PASSTHROUGH_PRESEND_MAX_RETRIES": "1",
        "BRIDGE_PASSTHROUGH_PRESEND_RETRY_DELAY_S": "0.001", "BRIDGE_PASSTHROUGH_PRESEND_RETRY_MAX_DELAY_S": "0.001",
        "BRIDGE_TELEMETRY_ENABLED": "false", "BRIDGE_RESILIENCE_ENABLED": "false", "BRIDGE_DETACHED_TURNS_ENABLED": "false", "CLAUDE_P_BRIDGE_KEY": BRIDGE_KEY,
    }
    for key, val in env.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr(facade, "_RUNTIME", facade._RuntimeState())
    facade._begin_retry_request(RetryBudgetConfig(), 1).release_unused()
    for _ in range(9):
        facade._RUNTIME.bucket.admit_primary()


def _bridge_json_ok(up: RecordingUpstream, handler: Any, _body: bytes) -> None:
    up.json(handler, {"id": "b1", "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": "from-bridge"}, "finish_reason": "stop"}]})


def _bridge_sse_ok(up: RecordingUpstream, handler: Any, _body: bytes) -> None:
    up.sse(handler, b'data: {"id":"b1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"from-bridge"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')


def _go_json_ok(up: RecordingUpstream, handler: Any, _body: bytes) -> None:
    up.json(handler, {"id": "g1", "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": "from-go"}, "finish_reason": "stop"}]})


def _agy_missing(up: RecordingUpstream, handler: Any, _body: bytes) -> None:
    up.json(handler, {"error": {"type": "model_unavailable", "code": "missing_5_5_on_account", "message": "missing_5_5_on_account"}}, status=503)


def _never_turn(_ctx: TurnContext, _sse: StreamSink | None) -> TurnResult:
    raise AssertionError("resident must not run")


@contextmanager
def _gateway(monkeypatch: pytest.MonkeyPatch, on_turn: Callable[..., TurnResult], bridge_respond: Callable[..., None],
             agy_respond: Callable[..., None], go_respond: Callable[..., None]) -> Iterator[tuple[int, RecordingUpstream, RecordingUpstream, RecordingUpstream]]:
    with RecordingUpstream() as bridge_up, RecordingUpstream() as agy_up, RecordingUpstream() as go_up:
        bridge_up.respond = lambda h, b: bridge_respond(bridge_up, h, b)
        agy_up.respond = lambda h, b: agy_respond(agy_up, h, b)
        go_up.respond = lambda h, b: go_respond(go_up, h, b)
        cat = _catalog(bridge_up.base_url, agy_up.base_url, go_up.base_url)
        adapters: dict[str, BackendAdapter] = {bid: PassthroughAdapter(bid, cat["backends"][bid], lambda: cat, server) for bid in (BRIDGE, "agy", "opencode-go-claude")}
        adapters["claude-p"] = _FakeClaudeAdapter("claude-p", cat["backends"]["claude-p"], lambda: cat, on_turn)
        for attr, val in {"FLEET": cat, "BACKENDS": _Registry(adapters), "AUTH_KEY": HUB_KEY, "BRIDGE_KEY": HUB_KEY,
                          "TOKEN_CACHE": server.TokenCache(path=server.ROOT / ".absent-tok.env", environ={"BRIDGE_KEY": HUB_KEY}),
                          "_PENALTY_TRACKER": SimpleNamespace(get_model_status=lambda _m: {"is_penalized": False}, record_start_success=lambda _m: None, record_start_failure=lambda _m, _r: None),
                          "GUARD": SimpleNamespace(snapshot=lambda: ("safe", (), 1 << 20)), "_shutting_down": False,
                          "_is_drain_enabled": lambda: False, "_log": lambda _m: None}.items():
            monkeypatch.setattr(server, attr, val)
        try:
            with RunningHTTPServer(server.Handler) as httpd:
                yield httpd.port, bridge_up, agy_up, go_up
        finally:
            for adapter in adapters.values():
                adapter.shutdown()


def _post(port: int, path: str, model: str, *, stream: bool = False) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    body = json.dumps({"model": model, "stream": stream, "messages": [{"role": "user", "content": "ping"}]}).encode("utf-8")
    try:
        conn.request("POST", path, body=body, headers={"Authorization": f"Bearer {HUB_KEY}", "Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


@pytest.mark.parametrize("stream", [False, True])
def test_hot_sonnet_precommit_502_fails_over_to_bridge_no_agy(monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    calls: list[str] = []

    def fail(_ctx: TurnContext, _sse: StreamSink | None) -> TurnResult:
        calls.append("claude-p")
        raise _resident_error(502, "resident_dispatch_failed")

    respond = _bridge_sse_ok if stream else _bridge_json_ok
    with _gateway(monkeypatch, fail, respond, _agy_missing, _go_json_ok) as (port, bridge_up, agy_up, go_up):
        status, _hdrs, raw = _post(port, "/v1/chat/completions", SONNET, stream=stream)
    assert calls == ["claude-p"] and status == 200 and b"from-bridge" in raw
    assert bridge_up.post_count == 1 and agy_up.post_count == 0 and go_up.post_count == 0


@pytest.mark.parametrize("path", SCOPED_PATHS)
@pytest.mark.parametrize("model", [HAIKU, SONNET])
def test_scoped_claude_code_double_and_single_v1_alias(monkeypatch: pytest.MonkeyPatch, model: str, path: str) -> None:
    calls: list[str] = []

    def fail(_ctx: TurnContext, _sse: StreamSink | None) -> TurnResult:
        calls.append("claude-p")
        raise _resident_error(502, "resident_dispatch_failed")

    with _gateway(monkeypatch, fail, _bridge_json_ok, _agy_missing, _go_json_ok) as (port, bridge_up, agy_up, go_up):
        status, _hdrs, raw = _post(port, path, model)
    assert calls == ["claude-p"] and status == 200 and b"from-bridge" in raw
    assert bridge_up.post_count == 1 and agy_up.post_count == 0 and go_up.post_count == 0


@pytest.mark.parametrize("path", ["/v1/providers/no-such/v1/chat/completions", "/v1/providers/no-such/chat/completions"])
def test_unknown_provider_404_both_url_forms(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    with _gateway(monkeypatch, _never_turn, _bridge_json_ok, _agy_missing, _go_json_ok) as (port, bridge_up, agy_up, go_up):
        status, _hdrs, _raw = _post(port, path, SONNET)
    assert status == 404 and bridge_up.post_count == 0 and agy_up.post_count == 0 and go_up.post_count == 0


def test_standard_haiku_stays_on_opencode_go_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    with _gateway(monkeypatch, _never_turn, _bridge_json_ok, _agy_missing, _go_json_ok) as (port, bridge_up, agy_up, go_up):
        status, _hdrs, raw = _post(port, "/v1/chat/completions", HAIKU)
    assert status == 200 and b"from-go" in raw
    assert go_up.post_count == 1 and bridge_up.post_count == 0 and agy_up.post_count == 0


def _assert_reserve_contract(fleet: dict[str, Any]) -> None:
    assert BRIDGE not in fleet["backends"]
    primary = fleet["backends"]["claude-p"]
    assert primary["kind"] == "stdio_resident" and primary["owned_by"] == "claude-p-bridge"
    models = {m["id"]: m for m in fleet["models"]}
    checks = (
        (SONNET, "claude-p", "agy", 20, SONNET_HASH),
        ("claude-opus-5-5", "claude-p", "agy", 20, SONNET_HASH),
        (HAIKU, "opencode-go-claude", "claude-p", 15, HAIKU_HASH),
    )
    for mid, primary_backend, reserve, prio, digest in checks:
        model = models[mid]
        assert model["backend"] == primary_backend and model["routing"]["catalog_hash"] == digest
        routes = {r["backend"]: r for r in model["routing"]["routes"]}
        assert BRIDGE not in routes and (routes[primary_backend]["weight"], routes[primary_backend]["priority"]) == (100, 10)
        assert (routes[reserve]["weight"], routes[reserve]["priority"]) == (0, prio)


def test_catalog_contract_fleet_reserve_and_owners() -> None:
    _assert_reserve_contract(json.loads((ROOT / "fleet.json").read_text(encoding="utf-8")))


def test_catalog_contract_compiler_projection() -> None:
    from core.fleet_compiler import compile_fleet
    _assert_reserve_contract(compile_fleet())


def test_effective_dynamic_weights_keep_bridge_reserve() -> None:
    from core.routing_contract import parse_routes
    from core.routing_weights_domain import apply_weight_overrides, validate_weights_document
    from core.transport_routing import route_order
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    sonnet = next(m for m in fleet["models"] if m["id"] == SONNET)
    doc = validate_weights_document({"schema_version": 1, "providers": {}, "models": {SONNET: {"claude-p": 100}}})
    eff = apply_weight_overrides(SONNET, sonnet["routing"], doc)
    assert {r["backend"]: r["weight"] for r in eff["routes"]} == {"claude-p": 100, "agy": 0}
    assert eff["catalog_hash"] == SONNET_HASH
    order = list(route_order(SONNET, {"routing": eff}, "sonnet-bridge-seed", None, parse_routes({"routing": eff})))
    assert order == ["claude-p", "agy"]


def test_zero_canon_claude_route_unchanged(tmp_path: Path) -> None:
    from core.stdio_resident.zero_canon_router import decide_zero_canon_route
    env = {"HUB_ZERO_CANON_ROUTING_ENABLED": "true", "BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "absent.json")}
    zc = decide_zero_canon_route("Zero-Canon", "claude-stream-json", environ=env, backend_id="claude-p")
    assert zc.kind == "ephemeral" and zc.is_ephemeral and zc.base_url == ""
    with pytest.raises(ValueError, match="retired_claude_bridge_port_9881"):
        decide_zero_canon_route("Zero-Canon", "claude-stream-json", environ={**env, "HUB_ZERO_CANON_CLAUDE_BRIDGE_URL": "http://127.0.0.1:9881/v1"}, backend_id="claude-p")


def _precommit_handler(logs: list[str] | None) -> SimpleNamespace:
    attempt = SimpleNamespace(state=AttemptState(phase=AttemptPhase.CONNECTING, committed=False))
    handler = SimpleNamespace(_transport_attempt=attempt, _headers_already_sent=False)
    if logs is not None:
        handler.log_message = lambda fmt, *args: logs.append(fmt % args)
    return handler


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_precommit_log_fallback_handler_port_and_env_gate(monkeypatch: pytest.MonkeyPatch, enabled: str) -> None:
    from core.resident_failover import maybe_raise_sse_precommit_refusal
    monkeypatch.setenv("BRIDGE_RESIDENT_PRECOMMIT_CODE_LOG_ENABLED", enabled)
    logs: list[str] = []
    lease = SimpleNamespace(record_failure=lambda exc: None)
    exc = _resident_error(502, "resident_dispatch_failed", "secret sk-ant-0123456789")
    with pytest.raises(RouteRefusal):
        maybe_raise_sse_precommit_refusal(_precommit_handler(logs), lease, exc, 0)
    assert len(logs) == (1 if enabled == "true" else 0)
    if logs:
        assert logs[0].startswith("resident_precommit_refusal status=502 code=resident_dispatch_failed exc_class=ResidentTurnError reason=")
        assert "sk-ant" not in logs[0] and "0123456789" not in logs[0]


def test_precommit_handler_without_log_port_still_raises() -> None:
    from core.resident_failover import maybe_raise_sse_precommit_refusal
    lease = SimpleNamespace(record_failure=lambda exc: None)
    with pytest.raises(RouteRefusal):
        maybe_raise_sse_precommit_refusal(_precommit_handler(None), lease, _resident_error(502, "resident_dispatch_failed"), 0)
