from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from adapters import ADAPTER_KINDS
from core import request_retry_dispatch as dispatch
from core.provider_manifest import read_yaml_file, validate_manifest
from core.request_retry_budget import (
    _permanent,
    begin_ledger_request,
    ledger_attempt_scope,
    ledger_request_scope,
)
from core.route_attempts import RouteRefusal, failover_from_mapping
from core.routing_contract import RouteSpec
from core.transport_routing import route_order

ROOT = Path(__file__).resolve().parent.parent
_RETRY_FLAGS: dict[str, bool] = {
    "request_retry_orchestrator_enabled": True,
    "request_retry_failover_enabled": True,
    "retry_replay_gate_fix_enabled": True,
    "retry_bucket_cold_start_fix_enabled": True,
    "retry_policy_facade_enabled": True,
}


def _load_fleet() -> dict[str, Any]:
    return json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))


def _json_refusal(status: int, error_type: str, message: str) -> RouteRefusal:
    payload = {"type": "error", "error": {"type": error_type, "message": message}}
    return RouteRefusal(
        status,
        response_headers=(("content-type", "application/json"),),
        response_body=json.dumps(payload).encode("utf-8"),
    )


def _configure_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    ledger_path = tmp_path / "ledger.sqlite3"
    cfg_path = tmp_path / "dynamic_config.json"
    cfg_path.write_text(json.dumps(_RETRY_FLAGS), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_PATH", str(ledger_path))
    for key, val in (
        ("BRIDGE_DURABLE_RETRY_LEDGER", "1"),
        ("BRIDGE_OPERATION_LEDGER_UNTRUSTED_ATTEMPT_CAP", "3"),
        ("BRIDGE_OPERATION_LEDGER_NO_OPERATION_ID_ATTEMPT_ROUTES", "claude-haiku-5-5"),
        ("BRIDGE_RETRY_BASE_DELAY_S", "0"),
        ("BRIDGE_ROUTE_CB_ENABLED", "true"),
        ("BRIDGE_ROUTE_CB_EVENTS", "false"),
    ):
        monkeypatch.setenv(key, val)
    return ledger_path


def _read_operation_row(ledger_path: Path) -> tuple[str, int]:
    conn = sqlite3.connect(ledger_path)
    try:
        rows = conn.execute("SELECT state, attempts FROM operations").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    return str(rows[0][0]), int(rows[0][1])


def _build_route(
    fleet: dict[str, Any], order: tuple[str, ...]
) -> tuple[Any, tuple[RouteSpec, ...]]:
    specs = tuple(
        RouteSpec(route_id=b, backend=b, weight=100, priority=i + 1)
        for i, b in enumerate(order)
    )
    routes = [
        {"route_id": s.route_id, "backend": s.backend, "weight": s.weight, "priority": s.priority}
        for s in specs
    ]
    backends = {
        name: SimpleNamespace(config=dict(cfg))
        for name, cfg in fleet["backends"].items()
    }
    handler = SimpleNamespace(
        path="/v1/chat/completions",
        connection=object(),
        headers={},
        _trace=SimpleNamespace(subagent_id=None),
        _emit=lambda _status: None,
        _telemetry_meta=lambda **_kw: None,
    )
    class _NullSink:
        def start(self, _status: object, _headers: object) -> None:
            pass

        def write(self, _data: object) -> None:
            pass

    host = SimpleNamespace(
        BACKENDS=backends,
        _client_gone=lambda _c: False,
        _HandlerSink=lambda _h, extra_headers=None: _NullSink(),
        _trace_headers=lambda _t: [],
    )
    route = SimpleNamespace(
        handler=handler,
        host=host,
        model_id="claude-haiku-5-5",
        model={
            "backend": order[0],
            "routing": {"enabled": True, "algorithm": "weighted-sha256-v1", "routes": routes},
        },
        request={"model": "claude-haiku-5-5", "stream": True},
        ingress=SimpleNamespace(raw=b"{}", hub_auth_ok=True),
    )
    return route, specs


class _FailoverPorts:
    def __init__(self, outcomes: Mapping[str, RouteRefusal | None]) -> None:
        self._outcomes = dict(outcomes)
        self.attempted: list[str] = []
        self._RUNTIME = SimpleNamespace(
            lock=threading.Lock(),
            route_cb=None,
            route_cb_config=None,
            route_cb_sink=None,
            breaker=None,
        )

    def _pin_effort(self, route: Any) -> Any:
        return route

    def _effort(self, route: Any) -> str:
        _ = route
        return ""

    def _credential_scope(self, route: Any, spec: RouteSpec) -> str:
        _ = route
        return spec.backend

    def _route_failover(self, route: Any, backend: str) -> Any:
        adapter = route.host.BACKENDS.get(backend)
        cfg = getattr(adapter, "config", None)
        return failover_from_mapping(cfg if isinstance(cfg, Mapping) else None)

    def _begin_retry_request(
        self, config: Any, max_attempts: int, allow_borrow: bool = True
    ) -> Any:
        _ = (config, max_attempts, allow_borrow)
        return begin_ledger_request()

    def _eligible(self, route: Any, spec: RouteSpec, policy: Any) -> bool:
        _ = (route, spec, policy)
        return True

    def _attempt(self, route: Any, spec: RouteSpec, body: bytes, attempt: Any) -> None:
        _ = (route, body, attempt)
        with ledger_attempt_scope():
            self.attempted.append(spec.backend)
            outcome = self._outcomes.get(spec.backend)
            if outcome is not None:
                raise outcome

    def note_attempt_error(self, route: Any, backend: str, err: BaseException) -> None:
        _ = (route, backend, err)

    def prepare_post_body(self, route: Any) -> bytes:
        return bytes(getattr(route.ingress, "raw", b"{}"))

    def flush_terminal(self, route: Any) -> None:
        _ = route


def test_opencode_go_claude_manifest_failover() -> None:
    raw = read_yaml_file(ROOT / "providers.d" / "opencode-go-claude.yaml")
    result = validate_manifest(raw, ADAPTER_KINDS, filename="opencode-go-claude.yaml")
    assert result.errors == ()
    assert result.manifest is not None
    failover = result.manifest.failover
    assert failover.statuses == (401, 402, 403, 429, 503)
    # F-001 AUTHZ_BYPASS: failover для 403 только по точным фразам, не по типу permission_error.
    assert "permission_error" not in failover.error_types
    assert "workspace access denied" in failover.message_markers
    assert "authentication_error" in failover.error_types
    assert failover.pool == "opencode-go"
    assert failover.quota_failover_opt_in is True


def test_haiku_fleet_route_order_preserves_reserves() -> None:
    haiku = next(m for m in _load_fleet()["models"] if m["id"] == "claude-haiku-5-5")
    assert list(route_order("claude-haiku-5-5", haiku, "seed-1")) == [
        "opencode-go-claude",
        "claude-p",
        "openkodo",
    ]


def test_permanent_respects_allow_failover(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    assert _permanent(RouteRefusal(403)) is True
    assert _permanent(RouteRefusal(403), allow_failover=True) is False
    assert _permanent(RouteRefusal(503)) is False


@pytest.mark.parametrize(
    ("order", "outcomes", "expected_attempted", "expected_state", "expected_attempts"),
    [
        pytest.param(
            ("opencode-go-claude", "claude-p"),
            {"opencode-go-claude": _json_refusal(403, "permission_error", "Workspace access denied"), "claude-p": None},
            ["opencode-go-claude", "claude-p"], "PUBLISHED", 2,
            id="case-a-403-permission-error-failover",
        ),
        pytest.param(
            ("opencode-go-claude", "claude-p"),
            {"opencode-go-claude": _json_refusal(401, "authentication_error", "Invalid credential"), "claude-p": None},
            ["opencode-go-claude", "claude-p"], "PUBLISHED", 2,
            id="case-b-401-authentication-error-failover",
        ),
        pytest.param(
            ("opencode-go-claude", "claude-p"),
            {"opencode-go-claude": _json_refusal(403, "internal_model_forbidden", "Internal model policy rejection"), "claude-p": None},
            ["opencode-go-claude"], "TERMINAL", 1,
            id="case-c-403-non-matching-terminal",
        ),
        pytest.param(
            ("claude-p",),
            {"claude-p": _json_refusal(403, "permission_error", "Workspace access denied")},
            ["claude-p"], "TERMINAL", 1,
            id="case-d-403-last-route-terminal",
        ),
        pytest.param(
            ("opencode-go-claude", "claude-p"),
            {
                "opencode-go-claude": _json_refusal(402, "payment_required", "Payment required"),
                "claude-p": None,
            },
            ["opencode-go-claude", "claude-p"], "PUBLISHED", 2,
            id="case-e-402-quota-failover",
        ),
        pytest.param(
            ("opencode-go-claude", "claude-p"),
            {
                "opencode-go-claude": _json_refusal(429, "rate_limit_error", "Rate limited"),
                "claude-p": None,
            },
            ["opencode-go-claude", "claude-p"], "PUBLISHED", 2,
            id="case-f-429-quota-failover",
        ),
        pytest.param(
            ("opencode-go-claude", "claude-p"),
            {
                "opencode-go-claude": _json_refusal(503, "api_error", "Service unavailable"),
                "claude-p": None,
            },
            ["opencode-go-claude", "claude-p"], "PUBLISHED", 2,
            id="case-g-503-failover",
        ),
    ],
)
def test_haiku_failover_end_to_end_ledger(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    order: tuple[str, ...],
    outcomes: Mapping[str, RouteRefusal | None],
    expected_attempted: list[str],
    expected_state: str,
    expected_attempts: int,
) -> None:
    ledger_path = _configure_env(monkeypatch, tmp_path)
    route, specs = _build_route(_load_fleet(), order)
    ports: Any = _FailoverPorts(outcomes)
    with ledger_request_scope(route):
        dispatch.run_request(route, specs, ports=ports, order=list(order))
    assert ports.attempted == expected_attempted
    state, attempts = _read_operation_row(ledger_path)
    assert state == expected_state
    assert attempts == expected_attempts
    assert not hasattr(route.handler, "_key_failover_check")
