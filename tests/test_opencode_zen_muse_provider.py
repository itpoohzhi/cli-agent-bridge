"""Контракты резерва Muse через Zen: каталог, квота и HTTP-провод без сети."""
from __future__ import annotations
import copy
import http.client
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock
import pytest
import yaml
from adapters import ADAPTER_KINDS
from adapters.passthrough_adapter import PassthroughAdapter
from core import muse_usage_failover as gate
from core import passthrough_exchange as exchange
from core.muse_usage_client import MuseUsageClient
from core.config_lock import check_lock
from core.config_validator import validate
from core.fleet_compiler import compile_from_disk
from core.http_post_context import PostRequestContext
from core.http_post_routing import resolve_post_route, prepare_route_request
from core.passthrough_facade import _selected
from core.provider_manifest import validate_manifest
from core.routing_contract import parse_routes
from core.subbridge_zero_canon import should_forward_review_profile
from core.transport_routing import RouteDraw
from core.zero_canon_http import filter_zero_canon_providers
from tests.unit._passthrough_tool_sink import _CollectSink, _MemorySocket
ROOT = Path(__file__).resolve().parents[1]
PROVIDER, MODEL = "opencode-zen-muse", "muse-ember-1.1"
ZEN_URL = "http://127.0.0.1:9883/v1"
USAGE = {"prompt_tokens": 4150, "completion_tokens": 80, "total_tokens": 4230, "reasoning_tokens": 17, "cached_tokens": 4096}
@pytest.fixture(scope="module")
def fleet() -> dict[str, Any]:
    return json.loads((ROOT / "fleet.json").read_text())
def _model(fleet: dict[str, Any], model_id: str = MODEL) -> dict[str, Any]:
    return next(m for m in fleet["models"] if m["id"] == model_id)
def test_catalog(fleet: dict[str, Any]) -> None:
    """AC1/2: валидный манифест, точная компиляция и неизменный primary."""
    manifest = yaml.safe_load((ROOT / "providers.d" / f"{PROVIDER}.yaml").read_text())
    assert validate_manifest(manifest, ADAPTER_KINDS, filename=f"{PROVIDER}.yaml").ok
    schema = json.loads((ROOT / "providers.d/_schema/provider-manifest.schema.json").read_text())
    assert validate(manifest, schema) == []
    compiled = compile_from_disk(kinds=ADAPTER_KINDS)
    assert compiled.fleet == fleet
    report = check_lock(ROOT / "fleet.json", ROOT / "catalog.lock.json", ROOT / "providers.d")
    assert (report.status, report.drifted, report.violations) == ("ok", False, ())
    model = _model(fleet)
    assert model["backend"] == "muse"
    attestation = compiled.sidecar["models"][MODEL]
    assert attestation["family"] == "Meta"
    assert attestation["quorum_eligible"] is False and attestation["status"] == "quarantine"
    routes = {r["backend"]: r for r in model["routing"]["routes"]}
    assert {(k, r["weight"], r["priority"]) for k, r in routes.items()} == { ("muse", 100, 10), (PROVIDER, 0, 50)}
    assert routes[PROVIDER]["upstream_model"] == "muse-ember-1.1-free"
    assert manifest["limits"] == {"max_concurrent": 128, "quota_group": "opencode-zen", "timeout_s": 600}
def _context(fleet: dict[str, Any], profile: str = "", model_id: str = MODEL) -> Any:
    """Полные порты ingress без подмены проверок допуска."""
    handler = SimpleNamespace(path="/v1/chat/completions", headers={}, _send=Mock(), _reject=Mock(), _reply_error=Mock(), _telemetry_meta=Mock())
    if profile:
        handler.headers["X-Review-Profile"] = profile
    adapters = {k: SimpleNamespace(config=v, kind=v["kind"], owned_by=v.get("owned_by", "")) for k, v in fleet["backends"].items()}
    backends = SimpleNamespace(get=adapters.get, pop=adapters.pop, adapters=adapters)
    host = SimpleNamespace(FLEET={"models": {m["id"]: copy.deepcopy(m) for m in fleet["models"]}},
        BACKENDS=backends, PROVIDER_SCOPES={}, INTERNAL_MODEL_IDS=set(), _auth_ok=lambda _h: True,
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda _m: False),
        _PENALTY_TRACKER=SimpleNamespace(get_model_status=lambda _m: {"is_penalized": False}),
        flag_enabled=lambda name: name in {"MUSE_USAGE_ROUTER_ENABLED", "BRIDGE_TRANSPORT_ROUTING_ENABLED"},
        _MUSE_USAGE_CLIENT=SimpleNamespace(get_snapshot=lambda: {"status": "exhausted", "reset_at": 42}))
    context = PostRequestContext(cast(Any, handler), cast(Any, host))
    context._request = {"model": model_id}
    return context
@pytest.mark.parametrize("profile", ["", "Zero-Canon"])
def test_exhausted_failover(fleet: dict[str, Any], profile: str) -> None:
    """AC6: finalize сохраняет маршруты, reserve исполняется, FLEET не мутирует."""
    context = _context(fleet, profile)
    before = copy.deepcopy(context.host.FLEET)
    route = resolve_post_route(context)
    assert route is not None and route.model["backend"] == PROVIDER
    assert [r.backend for r in parse_routes(route.model)] == [PROVIDER]
    assert list(RouteDraw(parse_routes(route.model), b"quota")) == [PROVIDER]
    assert prepare_route_request(route.request, route.model, MODEL)["model"] == MODEL + "-free"
    assert route.model["context_window"] == 1048576
    assert route.model["efforts"] == ["minimal", "low", "medium", "high", "xhigh", "max"]
    assert route.model.get("input") == before["models"][MODEL].get("input")
    assert context.host.FLEET == before
    context.handler._send.assert_not_called()
@pytest.mark.parametrize("case", ["single", "routing-off", "model-routing-disabled", "missing", "disabled", "route-disabled", "adapter-disabled", "negative-weight", "empty", "scope"])
def test_exhausted_without_backup(fleet: dict[str, Any], case: str) -> None:
    """AC6: недоступный резерв сохраняет точный прежний 503."""
    context = _context(fleet, model_id="muse-wonder-full-1.0" if case == "single" else MODEL)
    if case == "routing-off":
        context.host.flag_enabled = lambda n: n == "MUSE_USAGE_ROUTER_ENABLED"
    if case == "model-routing-disabled":
        context.host.FLEET["models"][MODEL]["routing"]["enabled"] = False
        candidate = SimpleNamespace(host=context.host, model=copy.deepcopy(context.host.FLEET["models"][MODEL]))
        before = copy.deepcopy(candidate.model)
        assert gate._failover(candidate) is False and candidate.model == before
    if case == "missing":
        context.host.BACKENDS.pop(PROVIDER)
    if case == "disabled":
        context.host.BACKENDS.adapters[PROVIDER].config = {"enabled": False}
    if case == "route-disabled":
        context.host.FLEET["models"][MODEL]["routing"]["routes"][1]["enabled"] = False
    if case == "adapter-disabled":
        context.host.BACKENDS.adapters[PROVIDER].enabled = False
    if case == "negative-weight":
        context.host.FLEET["models"][MODEL]["routing"]["routes"][1]["weight"] = -1
    if case == "empty":
        context.host.FLEET["models"][MODEL]["routing"]["routes"] = []
    if case == "scope":
        context.provider_id = "meta"
        context.host.PROVIDER_SCOPES = {"meta": ("muse",)}
        context.host._get_published_models = lambda: {MODEL: (context.host.BACKENDS.adapters["muse"], {})}
    assert resolve_post_route(context) is None
    context.handler._send.assert_called_once_with(503, {"error": { "message": "Muse quota exhausted", "type": "muse_usage_exhausted", "code": 503, "reset_at": 42}})
def test_healthy_draw_and_wire_model(fleet: dict[str, Any]) -> None:
    """AC3: primary выбирается первым, следующая попытка переписывает upstream ID."""
    context = _context(fleet)
    context.host._MUSE_USAGE_CLIENT.get_snapshot = lambda: {"status": "ok"}
    route = resolve_post_route(context)
    assert route is not None
    specs = parse_routes(route.model)
    for seed in range(10):
        assert list(RouteDraw(specs, str(seed).encode())) == ["muse", PROVIDER]
    selected, _ = _selected(route, next(s for s in specs if s.backend == PROVIDER))
    assert prepare_route_request(route.request, selected.model, MODEL)["model"] == MODEL + "-free"
def _response_body(stream: bool) -> bytes:
    """Готовит независимый ответ upstream с полной телеметрией."""
    base: dict[str, Any] = {"id": "chatcmpl-zen-muse", "model": "muse-ember-1.1-free", "created": 1}
    if not stream:
        return json.dumps({**base, "object": "chat.completion", "usage": USAGE, "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}).encode()
    chunks = [ {**base, "object": "chat.completion.chunk", "choices": [ {"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]}, {**base, "object": "chat.completion.chunk", "choices": [ {"index": 0, "delta": {}, "finish_reason": "stop"}]}, {**base, "object": "chat.completion.chunk", "choices": [], "usage": USAGE}, ]
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"
def _adapter_call(adapter: PassthroughAdapter, stream: bool, headers: dict[str, str], monkeypatch: pytest.MonkeyPatch, ) -> tuple[_CollectSink, Mock]:
    """Подменяет только соединение; адаптер обрабатывает настоящий HTTPResponse."""
    response = http.client.HTTPResponse(_MemorySocket(_response_body(stream), stream))
    response.begin()
    response.headers["X-Request-Id"] = "zen-muse-request"
    connection = Mock(spec=http.client.HTTPConnection)
    connection.sock = None
    connection.getresponse.return_value = response
    opened = Mock(return_value=connection)
    monkeypatch.setattr(adapter, "_open", opened)
    request: dict[str, Any] = {"model": "muse-ember-1.1-free", "stream": stream,
                               "messages": [{"role": "user", "content": "hi"}]}
    if stream:
        request["stream_options"] = {"include_usage": True}
    sink = _CollectSink()
    try:
        adapter.handle(path="/v1/chat/completions", request=request, raw_body=json.dumps(request).encode(), headers=headers, sink=sink)
    finally:
        response.close()
        connection.close()
    return sink, opened
def _assert_usage(sink: _CollectSink, stream: bool) -> None:
    """Проверяет независимую телеметрию в JSON и SSE."""
    assert sink.status == 200
    assert dict((k.lower(), v) for k, v in sink.headers)["x-request-id"] == "zen-muse-request"
    payloads = [json.loads(line[5:]) for line in sink.body.splitlines() if line.startswith(b"data:") and line[5:].strip() != b"[DONE]"] if stream else [json.loads(sink.body)]
    assert [p["usage"] for p in payloads if p.get("usage")] == [USAGE]
    if stream:
        assert sink.body.endswith(b"data: [DONE]\n\n")
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("profile", ["", "Zero-Canon"])
def test_usage_and_header_boundary(stream: bool, profile: str, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ) -> None:
    """Оба режима сохраняют usage и request-id, служебные заголовки остаются внутри."""
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "false")
    monkeypatch.setenv("OPENCODE_ZEN_BRIDGE_KEY", "test-zen-key")
    config = {k: v for k, v in fleet["backends"][PROVIDER].items() if k not in {"api_key_ref", "headers_from_json"}}
    adapter = PassthroughAdapter(PROVIDER, config, lambda: {})
    headers = {"X-Request-Id": "zen-muse-request", "X-Subagent-Id": "coder-muse"}
    if profile:
        headers["X-Review-Profile"] = profile
    try:
        providers = [{"backend": PROVIDER, "base_url": ZEN_URL}]
        assert filter_zero_canon_providers(providers, profile, codex_v2_enabled=True) == providers
        assert should_forward_review_profile("/v1", "external") is False
        with exchange.internal_trace_scope(headers.items()):
            wire = exchange._wire_headers(adapter, headers, 0, False, upstream_headers={})
            external = SimpleNamespace(config={**adapter.config, "trust_profile": "external"}, _base_path="/v1", _host="example.com", _port=443)
            outside = exchange._wire_headers(cast(Any, external), headers, 0, False, upstream_headers={})
            assert not {"x-review-profile", "x-subagent-id"} & {k.lower() for k in outside}
            sink, opened = _adapter_call(adapter, stream, headers, monkeypatch)
        wire_lower = {k.lower(): v for k, v in wire.items()}
        assert wire_lower["x-request-id"] == "zen-muse-request"
        assert wire_lower.get("x-review-profile") == (profile.lower() or None)
        assert wire_lower["x-subagent-id"] == "coder-muse"
        opened.assert_called_once()
        assert opened.call_args.args[2]["X-Request-Id"] == "zen-muse-request"
        actual = {k.lower(): v for k, v in opened.call_args.args[2].items()}
        assert actual.get("x-review-profile") == (profile or None)
        sent = json.loads(opened.call_args.args[1])
        if stream:
            assert sent["stream_options"] == {"include_usage": True}
        assert sent["model"] == "muse-ember-1.1-free"
        _assert_usage(sink, stream)
    finally:
        adapter.shutdown()
@pytest.mark.parametrize("profile", ["", "Zero-Canon"])
def test_presend_refusal_runs_reserve(fleet: dict[str, Any], profile: str, monkeypatch: pytest.MonkeyPatch, ) -> None:
    """AC3: реальный цикл попыток после отказа Muse вызывает резерв с upstream ID."""
    from core import passthrough_facade as facade
    from core.route_attempts import RouteRefusal
    monkeypatch.setenv("BRIDGE_ROUTE_CB_ENABLED", "0")
    monkeypatch.setattr(facade, "_RUNTIME", facade._RuntimeState())
    context = _context(fleet, profile)
    context.host._MUSE_USAGE_CLIENT.get_snapshot = lambda: {"status": "ok"}
    context.host._strip_passthrough_env = lambda raw, request: (raw, request)
    context.host._client_gone = lambda _conn: False
    context.host._HandlerSink = Mock(return_value=_CollectSink())
    context.host._trace_headers = lambda _trace: []
    context.host._PENALTY_TRACKER.record_terminal_outcome = Mock()
    context.host.json = json
    context.handler.connection = object()
    context.handler._trace = SimpleNamespace(subagent_id=None)
    route = resolve_post_route(context)
    assert route is not None
    calls = []
    def attempt(current: Any, spec: Any, _body: Any, _attempt: Any) -> None:
        calls.append(spec.backend)
        if spec.backend == "muse":
            raise RouteRefusal(401, (), b'{"error":{"message":"slot unavailable"}}')
        selected, _ = _selected(current, spec)
        wire = prepare_route_request(current.request, selected.model, MODEL)
        assert wire["model"] == "muse-ember-1.1-free"
    monkeypatch.setattr(facade, "_eligible", lambda *_args: True)
    monkeypatch.setattr(facade, "_attempt", attempt)
    facade._run_routes(route, parse_routes(route.model), "refusal-test", None)
    assert calls == ["muse", PROVIDER]
@pytest.mark.parametrize("status", ["ok", "unknown", "error", "off", "non-muse", "object"])
def test_usage_gate_edges(fleet: dict[str, Any], status: str) -> None:
    """AC6: неизвестная квота и ошибки fail-open; выключенный gate не читает квоту."""
    context = _context(fleet)
    client = Mock()
    client.get_snapshot.return_value = {"status": status}
    context.host._MUSE_USAGE_CLIENT = client
    if status == "error":
        client.get_snapshot.side_effect = RuntimeError("unavailable")
    if status == "off":
        context.host.flag_enabled = lambda n: n == "BRIDGE_TRANSPORT_ROUTING_ENABLED"
    if status == "non-muse":
        context.host.FLEET["models"][MODEL]["backend"] = PROVIDER
    if status == "object":
        client.get_snapshot.return_value = SimpleNamespace(status="exhausted", reset_at=42)
    route = resolve_post_route(context)
    assert route is not None
    assert route.model["backend"] == (PROVIDER if status in {"object", "non-muse"} else "muse")
    context.handler._send.assert_not_called()
    if status in {"off", "non-muse"}:
        client.get_snapshot.assert_not_called()

@pytest.mark.parametrize("raw,override,expected", [
    (None, None, 0.25), ("inf", None, 0.25), ("1000000", None, 0.25),
    ("1", None, 1.0), ("0", None, 0.0), ("0.6", None, 0.6), ("0.9", 0.4, 0.4),
])
def test_usage_wait_budget(raw: str | None, override: float | None, expected: float,monkeypatch: pytest.MonkeyPatch) -> None:
    """F-007: реальный тип клиента получает конечный бюджет, host имеет приоритет."""
    monkeypatch.delenv("MUSE_USAGE_ROUTER_WAIT_S", raising=False)
    if raw is not None:
        monkeypatch.setenv("MUSE_USAGE_ROUTER_WAIT_S", raw)
    client = Mock(spec=MuseUsageClient)
    host = SimpleNamespace(_MUSE_USAGE_CLIENT=client)
    reader = Mock(return_value=override)
    if override is not None:
        host._env_float = reader
    gate._MuseUsageGate().snapshot(host)
    client.get_snapshot.assert_called_once_with(wait_timeout_s=expected)
    if override is not None:
        reader.assert_called_once_with("MUSE_USAGE_ROUTER_WAIT_S", 0.25)

def test_stub_skips_wait_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-007: stub-клиент не читает и не парсит настройки ожидания."""
    client, reader = Mock(), Mock(side_effect=AssertionError("unexpected config read"))
    monkeypatch.setattr(gate, "parse_number", reader)
    gate._MuseUsageGate().snapshot(SimpleNamespace(_MUSE_USAGE_CLIENT=client, _env_float=reader))
    client.get_snapshot.assert_called_once_with()
    reader.assert_not_called()

@pytest.mark.parametrize("case", ["muse-alias", "missing-ingress", "unknown-selection", "selection-error"])
def test_failover_guard(fleet: dict[str, Any], case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """F-003/F-008: ошибки резерва сохраняют единственный точный ответ 503."""
    context = _context(fleet)
    route = SimpleNamespace(host=context.host, handler=context.handler, model=copy.deepcopy(_model(fleet)), ingress=None)
    selector = Mock(return_value="outside", side_effect=RuntimeError("selection") if case == "selection-error" else None)
    if case == "muse-alias":
        route.model["routing"]["routes"] = [{"backend": " Muse "}]
        context.host.BACKENDS.adapters[" Muse "] = context.host.BACKENDS.adapters["muse"]
        assert gate._available(route, {"backend": " Muse "}) is False
    elif case == "missing-ingress":
        route.host.PROVIDER_SCOPES = {"meta": ("muse",)}
        route.model["routing"]["routes"] = []
        assert gate._available(route, {"backend": PROVIDER}) is True
    else:
        monkeypatch.setattr(gate, "apply_filtered_routes", selector)
    assert gate.check_muse_usage_gate(route) is False
    if case in {"unknown-selection", "selection-error"}:
        selector.assert_called_once()
    context.handler._send.assert_called_once_with(503, {"error": { "message": "Muse quota exhausted", "type": "muse_usage_exhausted", "code": 503, "reset_at": 42}})
