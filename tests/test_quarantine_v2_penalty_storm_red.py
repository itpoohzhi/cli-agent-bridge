"""W0 red-repro: шторм штрафов 503 (quarantine v2 + RouteRefusal). До фикса все тесты ниже красные."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core import passthrough_facade as facade
from core.http_post_routing import _penalty_allowed
from core.quarantine_machine import Ledger, QuarantineConfig
from core.quarantine_machine.backoff import quarantine_duration
from core.quarantine_machine.models import make_default_record
from core.quarantine_v2_adapter import QuarantineV2Settings, QuarantineV2Tracker
from core.quarantine_v2_config import quarantine_config_sources
from core.quarantine_v2_format import format_status
from core.retry_control import MAX_RETRY_RATIO, RetryReservation, RetryTokenBucket
from core.route_attempts import RouteRefusal
from core.route_cb import resolve_provider
from core.routing_contract import ROUTING_ALGORITHM, normalize_routes, parse_routes
from core.log_redaction import redact_log_text
from core.resident_failover import handle_json_resident_error
from core.routing_weights_domain import WeightsOverrideDoc, apply_weight_overrides
from core.stdio_resident.sse_error_bridge import sanitize_log_text
from core.stdio_resident.turn_error_sse import ResidentTurnError, TurnErrorResponse
from core.transport_routing import route_order

pytestmark = pytest.mark.red_repro
T0 = 1_750_000_000.0
KEY = "m|bridge"
FLOOR_ENV = "BRIDGE_QUARANTINE_V2_PROBE_RETRY_AFTER_FLOOR_S"
CODES = ("resident_precommit_refusal", "resident_protocol_failed", "zero_canon_tool_event_forbidden")
KILL_ENV = "BRIDGE_ROUTING_ZERO_WEIGHT_OVERRIDE_EXCLUDE"
FORMAT_ENV = "BRIDGE_QUARANTINE_V2_"

def _tracker(tmp_path: Path, clock: list[float], cfg: QuarantineConfig | None = None) -> QuarantineV2Tracker:
    state = tmp_path / "qv2"
    state.mkdir(parents=True, exist_ok=True)
    (state / "he.json").write_text('{"version": 1, "entries": {}}', encoding="utf-8")
    settings = QuarantineV2Settings(
        state_dir=state, hard_exclude_path=state / "he.json", model_notes_path=None,
        default_transport="bridge", tick_interval_s=1.0, gc_interval_s=10.0, cfg=cfg or QuarantineConfig(),
    )
    return QuarantineV2Tracker(settings, clock=lambda: clock[0])

def _seed(tracker: QuarantineV2Tracker, **fields: Any) -> None:
    rec: Any = make_default_record(KEY)
    rec.update(fields)
    Ledger(tracker.storage_path.parent).transact(lambda d: (True, d["records"].__setitem__(KEY, rec)))

def _records(tracker: QuarantineV2Tracker) -> dict[str, Any]:
    return tracker.get_quarantine_payload()["v2"]["records"]

class _Sink:
    def __init__(self, handler: Any, extra_headers: Any = None) -> None:
        self.status, self._client_gone_flag = 0, False

    def start(self, status: int, headers: Any) -> None:
        self.status = int(status)

    def error_type(self) -> str:
        return ""
def _host(tracker: Any, backends: dict[str, Any]) -> Any:
    registry = SimpleNamespace(register=lambda *_a: None, finish=lambda _i: None)
    return SimpleNamespace(
        TURN_MANAGER=None, REQUEST_ATTRIBUTION_ENABLED=False, FLAG_TELEMETRY="t", FLEET={}, BACKENDS=backends,
        flag_enabled=lambda _f: False, _HandlerSink=_Sink, _trace_headers=lambda _t: [], _log=lambda _m: None,
        _strip_passthrough_env=lambda raw, req: (raw, req), get_registry=lambda: registry,
        _resolve_model_alias=lambda m, _models: (m,), _passthrough_discard_reason=lambda _s, _e: "",
        _client_gone=lambda _c: False, _PENALTY_TRACKER=tracker,
    )
def _funded_reservation(_config: Any, eligible: int) -> RetryReservation:
    """Бюджет retry стартует пустым; наполняем его admit_primary до нужного числа токенов."""
    bucket = RetryTokenBucket({"capacity": eligible, "retry_ratio": MAX_RETRY_RATIO, "max_total_attempts": eligible})
    while bucket.tokens < eligible:
        bucket.admit_primary()
    return bucket.reserve(eligible)
def _drive(monkeypatch: pytest.MonkeyPatch, tracker: Any, plan: dict[str, RouteRefusal], cli_exc: ResidentTurnError | None = None) -> None:
    """Один логический запрос: _run_routes перебирает backends, каждый отказывает RouteRefusal."""
    host = _host(tracker, {b: SimpleNamespace(config={"failover_statuses": [429, 503]}) for b in plan})
    lease = SimpleNamespace(record_success=lambda: None, record_failure=lambda: None, record_discard=lambda _r: None)
    handler = SimpleNamespace(
        path="/v1/chat/completions", headers={}, _trace=None, connection=None, _transport_attempt=None,
        _headers_already_sent=False, _current_lease=lambda: lease, _telemetry_meta=lambda **_k: None,
        _trace_log_fields=lambda: "", _telemetry_passthrough_done=lambda _s: None,
    )

    def attempt(route: Any, spec: Any, _body: Any, att: Any) -> None:
        if cli_exc is not None:  # CLI pre-commit (AD-011): RouteRefusal минует serve_passthrough
            route.handler._transport_attempt = att
            handle_json_resident_error(route.handler, SimpleNamespace(record_failure=lambda _e: None), cli_exc, lambda _m: None)
        def handle(**_kw: Any) -> None:
            raise plan[spec.backend]

        adapter = SimpleNamespace(id=spec.backend, limits=SimpleNamespace(), handle=handle)
        call = facade.PassthroughCall(adapter=adapter, raw=b"{}", request={"model": "m"}, model_id="m")
        route.handler._transport_attempt = att
        try:
            facade.serve_passthrough(route.handler, route.host, call)
        finally:
            route.handler._transport_attempt = None

    for name, value in (("_eligible", lambda *_a: True), ("_attempt", attempt), ("prepare_post_body", lambda _r: None),
                        ("emit_route_failure", lambda *_a: None), ("finalize_routes_exit", lambda *_a: None),
                        ("_RUNTIME", facade._RuntimeState()), ("_begin_retry_request", _funded_reservation)):
        monkeypatch.setattr(facade, name, value)
    routing = {"catalog_hash": "h", "routes": []}
    route = SimpleNamespace(host=host, handler=handler, model_id="m", model={"routing": routing}, request={"model": "m"}, alias_effort=None)
    specs = normalize_routes([{"route_id": b, "backend": b, "weight": 100, "priority": i} for i, b in enumerate(plan)])
    facade._run_routes(route, specs, "seed", None)
def test_three_failover_refusals_make_one_quarantine_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = _tracker(tmp_path, [T0])
    _drive(monkeypatch, tracker, {b: RouteRefusal(503) for b in ("b0", "b1", "b2")})
    recs = _records(tracker)
    assert len(recs) == 1 and sum(r["fails"] for r in recs.values()) == 1, recs
def test_quota_429_retry_after_sets_cooldown_on_actual_transport(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = _tracker(tmp_path, [T0])
    _drive(monkeypatch, tracker, {"gw-1": RouteRefusal(429, (("Retry-After", "60"),))})
    recs = _records(tracker)
    assert list(recs) == ["m|gw-1"], recs
    assert recs["m|gw-1"]["is_penalized"] and recs["m|gw-1"]["remaining_cooldown"] == 60.0, recs
def _to_probe(tracker: QuarantineV2Tracker, clock: list[float]) -> None:
    _seed(tracker, state="PROBE", amnesty_at=clock[0])
    assert tracker.try_acquire_probe("m") is True
def _retry_after(tracker: QuarantineV2Tracker) -> str:
    sent: list[Any] = []
    handler = SimpleNamespace(_send=lambda status, body, extra_headers=None: sent.append((status, extra_headers)))
    route = SimpleNamespace(host=SimpleNamespace(_PENALTY_TRACKER=tracker), model_id="m", handler=handler)
    assert _penalty_allowed(route, "m") is False
    assert sent[0][0] == 503
    return sent[0][1]["Retry-After"]
def test_probe_busy_retry_after_is_lease_remainder_with_floor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FLOOR_ENV, raising=False)
    clock, cfg = [T0], QuarantineConfig()
    tracker = _tracker(tmp_path, clock)
    _to_probe(tracker, clock)
    assert int(_retry_after(tracker)) == cfg.PROBE_LOCK_SECONDS
    clock[0] = T0 + cfg.PROBE_LOCK_SECONDS - 1
    assert int(_retry_after(tracker)) == cfg.QUOTA_RESET_MIN_SECONDS
    assert tracker.get_model_status("m")["retry_after_s"] == cfg.QUOTA_RESET_MIN_SECONDS
def _probe_lease() -> Any:
    try:
        return importlib.import_module("core.quarantine_machine.probe_lease")
    except ImportError as exc:
        pytest.fail(f"core.quarantine_machine.probe_lease отсутствует (AD-003): {exc}")
def _probe_record() -> dict[str, Any]:
    rec: dict[str, Any] = dict(make_default_record(KEY))
    rec["state"] = "PROBE"
    return rec
def test_probe_lease_follows_heartbeat_across_853s_turn() -> None:
    lease, cfg, rec = _probe_lease(), QuarantineConfig(), _probe_record()
    lease.bind_probe(rec, "req-1", T0, cfg)
    now, step = T0, cfg.PROBE_LOCK_SECONDS // 3
    while now - T0 < 853:
        now += step
        lease.heartbeat_probe(rec, "req-1", now, cfg)
        assert rec["probe_locked_until"] == now + cfg.PROBE_LOCK_SECONDS
    assert rec["probe_request_id"] == "req-1" and rec["probe_last_activity_at"] == now

def test_probe_release_is_bound_to_request_id() -> None:
    lease, cfg, rec = _probe_lease(), QuarantineConfig(), _probe_record()
    lease.bind_probe(rec, "req-1", T0, cfg)
    lease.release_probe(rec, "other", "client_gone")
    assert rec["probe_locked_until"] is not None and rec["probe_request_id"] == "req-1"
    lease.release_probe(rec, "req-1", "client_gone")
    assert rec["probe_locked_until"] is None and rec["probe_request_id"] is None

def test_old_owner_late_event_rejected_while_new_legacy_lock_alive(tmp_path: Path) -> None:
    clock, cfg = [T0], QuarantineConfig()
    tracker = _tracker(tmp_path, clock)
    _seed(tracker, state="PROBE", amnesty_at=T0, escalation_level=1)
    assert tracker.try_acquire_probe("m", request_id="A") is True
    clock[0] += cfg.PROBE_LOCK_SECONDS + 1
    assert tracker.try_acquire_probe("m") is True
    tracker.record_start_failure("m", "http_503", request_id="A")
    tracker.record_start_success("m", request_id="A")
    st = Ledger(tracker.storage_path.parent).read_snapshot()["records"][KEY]
    assert (st["state"], st["escalation_level"], st["healthy_streak"]) == ("PROBE", 1, 0), st

def test_idle_probe_returns_live_and_keeps_escalation(tmp_path: Path) -> None:
    clock, cfg = [T0], QuarantineConfig()
    tracker = _tracker(tmp_path, clock)
    _seed(tracker, state="PROBE", amnesty_at=T0, escalation_level=2)
    for _ in range(cfg.MAX_PROBE_EXTENSIONS + 1):
        clock[0] += cfg.PROBE_WINDOW_SECONDS
        assert tracker.tick_now()
    st = _records(tracker)[KEY]
    assert st["state"] == "LIVE" and st["escalation_level"] == 2, st
    for _ in range(cfg.STORM_N):
        tracker.record_start_failure("m", "http_503")
    clock[0] += cfg.LANDING_DELAY_SECONDS
    assert tracker.tick_now()
    st = _records(tracker)[KEY]
    assert st["state"] == "QUARANTINE" and st["escalation_level"] == 2, st
    assert st["penalized_until"] == clock[0] + quarantine_duration(2, cfg)

def test_transport_class_failures_do_not_count(tmp_path: Path) -> None:
    tracker = _tracker(tmp_path, [T0])
    for reason in ("http_502", "http_504", "connection reset", "connect timeout"):
        tracker.record_start_failure("m", reason)
    assert _records(tracker).get(KEY, {}).get("fails", 0) == 0

def test_resolve_provider_merges_slots_by_failover_pool() -> None:
    backends = {f"dashscope-intl-{i}": SimpleNamespace(config={"failover_pool": "dashscope-intl"}) for i in range(1, 5)}
    route = SimpleNamespace(host=SimpleNamespace(BACKENDS=backends))
    providers = {resolve_provider(route, SimpleNamespace(provider=None, backend=b)) for b in backends}
    assert providers == {"dashscope-intl"}, providers

def _order(routes: list[dict[str, Any]], overrides: dict[str, dict[str, int]], eligible: bool = False) -> list[str]:
    routing = {"enabled": True, "algorithm": ROUTING_ALGORITHM, "catalog_hash": "h", "routes": routes}
    doc = WeightsOverrideDoc(1, {}, overrides, "2026-12-02T00:00:00Z", "test") if overrides else None
    model = {"routing": apply_weight_overrides("m", routing, doc)}
    return list(route_order("m", model, "seed", eligible=parse_routes(model) if eligible else None))

def _two_routes(weight_x: int) -> list[dict[str, Any]]:
    return [{"route_id": "a", "backend": "a", "weight": 100, "priority": 0},
            {"route_id": "x", "backend": "x", "weight": weight_x, "priority": 1}]

def test_operator_zero_weight_override_is_excluded_from_reserves() -> None:
    assert _order(_two_routes(50), {"m": {"x": 0}}) == ["a"]

def test_fleet_zero_weight_reserve_is_preserved() -> None:
    assert _order(_two_routes(0), {}) == ["a", "x"]

def _resident_503(code: str = "resident_protocol_failed") -> ResidentTurnError:
    body: dict[str, Any] = {"error": {"message": "resident failed", "type": "upstream_error", "code": code}}
    return ResidentTurnError(TurnErrorResponse(503, "upstream_error", code, "resident failed", "", body))

def test_cli_precommit_refusal_is_recorded_once_at_terminal_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = _tracker(tmp_path, [T0])
    plan = {b: RouteRefusal(503) for b in ("b0", "b1", "b2")}
    _drive(monkeypatch, tracker, plan, cli_exc=_resident_503())
    recs = _records(tracker)
    assert len(recs) == 1 and sum(r["fails"] for r in recs.values()) == 1, recs
    assert next(iter(recs)) in {f"m|{b}" for b in plan}, recs  # фактический transport, не default "bridge"

def test_hung_probe_without_heartbeat_escalates_after_idle_window() -> None:
    lease, cfg, rec = _probe_lease(), QuarantineConfig(), _probe_record()
    idle = float(cfg.PROBE_LOCK_SECONDS * 3)
    lease.bind_probe(rec, "req-1", T0, cfg)
    assert lease.heartbeat_probe(rec, "req-1", T0 + idle, cfg, idle) is True
    assert lease.heartbeat_probe(rec, "foreign", T0 + idle, cfg, idle) is False
    stalled = T0 + 2 * idle + 1
    assert lease.heartbeat_probe(rec, "req-1", stalled, cfg, idle) is False
    assert lease.lease_expired(rec, stalled, idle) and not lease.accepts_probe_event(rec, "req-1", stalled, idle)

def test_zero_weight_kill_switch_restores_legacy_reserve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.delenv(KILL_ENV, raising=False)
    assert _order(_two_routes(50), {"m": {"x": 0}}) == ["a"]
    monkeypatch.setenv(KILL_ENV, "0")
    assert _order(_two_routes(50), {"m": {"x": 0}}) == ["a", "x"]

_SECRETS = ("sk-" + "aB3dE5fG7hJ9kL1mN3pQ5rS7", "Bearer " + "Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Jh1")

@pytest.mark.parametrize("scrub", [sanitize_log_text, redact_log_text])
@pytest.mark.parametrize("code", CODES)
def test_system_reason_codes_stay_visible_while_secrets_are_masked(scrub: Callable[[str], str], code: str) -> None:
    out = scrub(f"{code} status=503 token={_SECRETS[0]} Authorization: {_SECRETS[1]}")
    assert code in out and "***" in out
    assert _SECRETS[0] not in out and _SECRETS[1].split()[1] not in out
    assert scrub("unknown_" + "x" * 30) == "***"

@pytest.mark.parametrize("code", CODES)
def test_precommit_refusal_log_keeps_code_visible(code: str) -> None:
    attempt, lines = SimpleNamespace(state=SimpleNamespace(committed=False)), list[str]()
    handler = SimpleNamespace(_transport_attempt=attempt, _headers_already_sent=False)
    lease = SimpleNamespace(record_failure=lambda _e: None)
    with pytest.raises(RouteRefusal) as info:
        handle_json_resident_error(handler, lease, _resident_503(code), lines.append)
    assert info.value.status_code == 503 and len(lines) == 1 and "resident_precommit_refusal" in lines[0] and f"code={code}" in lines[0], lines

def test_eligible_branch_excludes_operator_zero_weight_and_keeps_fleet_reserve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.delenv(KILL_ENV, raising=False)
    assert _order(_two_routes(50), {"m": {"x": 0}}, eligible=True) == ["a"]
    assert _order(_two_routes(0), {}, eligible=True) == ["a", "x"]
    monkeypatch.setenv(KILL_ENV, "0")
    assert _order(_two_routes(50), {"m": {"x": 0}}, eligible=True) == ["a", "x"]

@pytest.mark.parametrize(("raw", "expected"), [(0.4, "1"), (1.9, "2"), (True, None), (float("inf"), None)])
def test_penalty_retry_after_header_is_ceiled_and_safe(raw: Any, expected: str | None) -> None:
    stat = {"is_penalized": True, "retry_after_s": raw, "remaining_cooldown": 0.2, "penalized_until": T0}
    sent: list[Any] = []
    handler = SimpleNamespace(_send=lambda _s, _b, extra_headers=None: sent.append(extra_headers))
    route = SimpleNamespace(host=SimpleNamespace(_PENALTY_TRACKER=SimpleNamespace(get_model_status=lambda _k: stat)), model_id="m", handler=handler)
    assert _penalty_allowed(route, "m") is False
    header = sent[0]["Retry-After"]
    assert header == expected if expected else int(header) >= 1

def test_format_status_keeps_keyword_mode_and_config_sources_report_only_valid_env() -> None:
    dec = SimpleNamespace(allowed=True, reason="ALLOWED", would_deny=False)
    assert format_status(KEY, dec, None, T0, mode="shadow")["mode"] == "shadow"
    src = quarantine_config_sources({FORMAT_ENV + "STORM_N": "abc", FORMAT_ENV + "PROBE_IDLE_FAIL_OPEN": "broken", FORMAT_ENV + "SPARSE_M": "4"})
    assert (src["STORM_N"], src["PROBE_IDLE_FAIL_OPEN"], src["SPARSE_M"]) == ("default", "default", "env")

