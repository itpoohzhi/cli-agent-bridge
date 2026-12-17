"""Unit, FSM, and driver tests for per-model Codex serviceTier policy."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.stdio_resident import codex_protocol_fsm as fsm  # noqa: E402
from core.stdio_resident import codex_service_tier as st  # noqa: E402
from core.stdio_resident.codex_driver import CodexAppServerV2Driver  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_fast_flag_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(st.FAST_FLAG_PATH_ENV, str(tmp_path / "codex-fast-flag.json"))
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))


class _Line:
    def __init__(self, line: str) -> None:
        self.line = line
        self.is_stderr = False


class _MockHandle:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.written: list[dict[str, Any]] = []
        self._responses = list(responses)

    def write(self, data: bytes) -> None:
        self.written.append(json.loads(data.decode("utf-8")))

    def read_stdout_line(self, timeout_s: float = 5.0) -> _Line | None:
        _ = timeout_s
        return _Line(json.dumps(self._responses.pop(0))) if self._responses else None


def test_default_policy_enables_fast_only_for_terra() -> None:
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env={}) == "fast"
    assert st.resolve_codex_service_tier("  GPT-6.1-TERRA  ", env={}) == "fast"
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env={}) is None
    assert st.resolve_codex_service_tier("gpt-6.2-sol", env={}) is None
    assert st.resolve_codex_service_tier("default", env={}) is None
    assert st.resolve_codex_service_tier(None, env={}) is None


@pytest.mark.parametrize("raw", ["0", "false", "FALSE", "no", "off", "disabled", "disable", "offf", "2"])
def test_global_kill_switch_disables_default_and_explicit_tiers(raw: str) -> None:
    env = {st.SERVICE_TIER_ENABLED_ENV: raw}
    assert st.is_service_tier_enabled(env) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) is None
    assert st.resolve_codex_service_tier("gpt-6.1-sol", explicit="fast", env=env) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", explicit="priority", env=env) is None
    for truthy in ("1", "true", "YES", "on", "enabled", ""):
        assert st.is_service_tier_enabled({st.SERVICE_TIER_ENABLED_ENV: truthy}) is True


def test_env_model_overrides_and_invalid_tier_fail_closed() -> None:
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-terra=default"}) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env={st.MODEL_SERVICE_TIERS_ENV: "off"}) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-terra=priority"}) == "priority"
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-sol=fast"}) == "fast"
    # F-013: unrecognized tiers fail closed to default (never fall back to paid fast).
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-sol=flex"}) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-terra=flex"}) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", explicit="flex", env={}) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", explicit=123, env={}) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", explicit=True, env={}) is None


def test_daemon_kill_switch_cannot_be_reenabled_by_ctx_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-001 (Cycle 2): daemon BRIDGE_CODEX_SERVICE_TIER_ENABLED=0 always beats ctx_env='1'/''."""
    assert st.resolve_codex_service_tier("gpt-6.1-terra", explicit="default", env={}) is None
    assert st.resolve_codex_service_tier("gpt-6.1-sol", explicit="fast", env={}) == "fast"

    monkeypatch.setenv(st.SERVICE_TIER_ENABLED_ENV, "0")
    for ctx_env in ({}, {"PATH": "/usr/bin"}, {st.SERVICE_TIER_ENABLED_ENV: "1"}, {st.SERVICE_TIER_ENABLED_ENV: ""}):
        eff = st.effective_env_for_service_tier(ctx_env)
        assert st.resolve_codex_service_tier("gpt-6.1-terra", env=eff) is None
        assert st.resolve_codex_service_tier("gpt-6.1-terra", explicit="fast", env=eff) is None

    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    ctx_off = st.effective_env_for_service_tier({st.SERVICE_TIER_ENABLED_ENV: "0"})
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=ctx_off) is None


def test_fsm_rejects_invalid_flex_tier_and_case_insensitive_model_match() -> None:
    ev = fsm.EventKind
    s, _ = fsm.transition(fsm.ProtocolState(), fsm.ProtocolEvent(ev.START_INITIALIZE))
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": 1, "result": {"userAgent": "codex/0.173.0"}}, s.epoch))
    s, thr_fx = fsm.transition(s, fsm.ProtocolEvent(ev.START_THREAD, {"model": "gpt-6.1-terra", "service_tier": "flex"}))
    assert "serviceTier" not in cast(dict[str, Any], thr_fx[0].payload["params"])
    assert s.requested_service_tier is None

    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": s.pending_request_id, "result": {"thread": {"id": "thr-f"}}}, s.epoch))
    s, turn_fx = fsm.transition(s, fsm.ProtocolEvent(ev.START_TURN, {"prompt": "hi", "model": "gpt-6.1-terra", "service_tier": "flex"}))
    assert "serviceTier" not in cast(dict[str, Any], turn_fx[0].payload["params"])
    assert st.resolve_turn_wire_tier(None, "fast", model="GPT-6.1-TERRA", current_model="gpt-6.1-terra") == ("fast", "fast")
    # F-014: unrecognized/non-str tier on a warm fast thread fails closed to one-shot default reset.
    assert st.resolve_turn_wire_tier("flex", "fast", model="gpt-6.1-terra", current_model="gpt-6.1-terra") == ("default", None)
    assert st.resolve_turn_wire_tier(123, "fast", model="gpt-6.1-terra", current_model="gpt-6.1-terra") == ("default", None)
    assert st.resolve_turn_wire_tier("flex", None, model="gpt-6.1-terra", current_model="gpt-6.1-terra") == (None, None)


def test_fsm_warm_fast_thread_direct_invalid_tier_resets_fail_closed() -> None:
    """F-014 regression: direct FSM START_TURN with unrecognized service_tier='flex' on warm fast thread resets to 'default'."""
    ev = fsm.EventKind
    s, _ = fsm.transition(fsm.ProtocolState(), fsm.ProtocolEvent(ev.START_INITIALIZE))
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": 1, "result": {"userAgent": "codex/0.173.0"}}, s.epoch))
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.START_THREAD, {"model": "gpt-6.1-terra", "service_tier": "fast"}))
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": s.pending_request_id, "result": {"thread": {"id": "thr-w"}}}, s.epoch))
    assert s.requested_service_tier == "fast"
    s, turn_fx = fsm.transition(s, fsm.ProtocolEvent(ev.START_TURN, {"prompt": "hi", "model": "gpt-6.1-terra", "service_tier": "flex"}))
    assert cast(dict[str, Any], turn_fx[0].payload["params"])["serviceTier"] == "default"
    assert s.requested_service_tier is None


def test_fsm_emits_service_tier_tracks_actual_and_resets_on_model_switch() -> None:
    ev, ph = fsm.EventKind, fsm.ProtocolPhase
    s, _ = fsm.transition(fsm.ProtocolState(), fsm.ProtocolEvent(ev.START_INITIALIZE))
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": 1, "result": {"userAgent": "codex/0.173.0"}}, s.epoch))
    tp = {"model": "gpt-6.1-terra", "cwd": "/tmp/zc", "zero_canon": True, "service_tier": "fast"}
    s, thr_fx = fsm.transition(s, fsm.ProtocolEvent(ev.START_THREAD, tp))
    assert cast(dict[str, Any], thr_fx[0].payload["params"])["serviceTier"] == "fast"

    th_ok = {"thread": {"id": "thr-terra"}, "model": "gpt-6.1-terra", "serviceTier": "priority"}
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": s.pending_request_id, "result": th_ok}, s.epoch))
    assert s.phase is ph.THREAD_READY and s.actual_service_tier == "priority"

    up = {"prompt": "PING", "model": "gpt-6.1-terra", "effort": "low", "service_tier": "fast", "service_tier_resolved": True}
    s, turn_fx = fsm.transition(s, fsm.ProtocolEvent(ev.START_TURN, up))
    assert cast(dict[str, Any], turn_fx[0].payload["params"])["serviceTier"] == "fast"
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": s.pending_request_id, "result": {"turn": {"id": "trn-1"}}}, s.epoch))
    done = {"method": "turn/completed", "params": {"threadId": "thr-terra", "turn": {"id": "trn-1", "status": "completed", "serviceTier": "default"}}}
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, done, s.epoch))
    assert s.phase is ph.COMPLETED and s.actual_service_tier == "default"

    s2, turn2_fx = fsm.transition(s, fsm.ProtocolEvent(ev.START_TURN, {"prompt": "PING2", "model": "gpt-6.1-sol", "effort": "low"}))
    assert cast(dict[str, Any], turn2_fx[0].payload["params"])["serviceTier"] == "default"
    assert s2.requested_service_tier is None


def _boot_driver(model: str, resp_tier: str) -> tuple[CodexAppServerV2Driver, _MockHandle]:
    drv = CodexAppServerV2Driver()
    handle = _MockHandle([
        {"id": 1, "result": {"userAgent": "codex/0.173.0"}},
        {"id": 2, "result": {"thread": {"id": "thr-1"}, "model": model, "serviceTier": resp_tier}},
    ])
    assert drv.run_handshake(handle) is True
    assert drv.prepare_turn(handle, {"model": model, "cwd": "/tmp/zc", "review_profile": "standard", "env": {}}) is True
    return drv, handle


def _complete_turn(drv: CodexAppServerV2Driver, turn_id: str) -> None:
    _ = drv.decode_line(json.dumps({"id": drv.protocol_state.pending_request_id, "result": {"turn": {"id": turn_id}}}))
    _ = drv.decode_line(json.dumps({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"id": turn_id, "status": "completed"}}}))


def test_driver_v2_wires_fast_for_terra_inherits_model_and_omits_for_sol(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-011 regression: encode_turn('PING') without turn_context inherits thread model and keeps 'fast'."""
    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(st.MODEL_SERVICE_TIERS_ENV, raising=False)
    drv, handle = _boot_driver("gpt-6.1-terra", "priority")
    assert handle.written[2]["params"]["serviceTier"] == "fast"
    t1 = json.loads(drv.encode_turn("PING").decode("utf-8"))
    assert t1["params"]["serviceTier"] == "fast"
    _complete_turn(drv, "trn-1")

    drv_sol, h_sol = _boot_driver("gpt-6.1-sol", "default")
    assert "serviceTier" not in h_sol.written[2]["params"]
    turn_sol = json.loads(drv_sol.encode_turn("PING", {"model": "gpt-6.1-sol", "effort": "high", "env": {}}).decode("utf-8"))
    assert "serviceTier" not in turn_sol["params"]


@pytest.mark.parametrize(
    "turn2_ctx_extra,env_key,env_val",
    [
        ({}, st.SERVICE_TIER_ENABLED_ENV, "0"),
        ({"env": {st.SERVICE_TIER_ENABLED_ENV: "1"}}, st.SERVICE_TIER_ENABLED_ENV, "0"),
        ({"env": {st.SERVICE_TIER_ENABLED_ENV: ""}}, st.SERVICE_TIER_ENABLED_ENV, "0"),
        ({}, st.MODEL_SERVICE_TIERS_ENV, "gpt-6.1-terra=default"),
        ({"service_tier": "default"}, None, None),
    ],
)
def test_warm_thread_same_model_resets_to_default_on_kill_switch_or_override(
    monkeypatch: pytest.MonkeyPatch,
    turn2_ctx_extra: dict[str, Any],
    env_key: str | None,
    env_val: str | None,
) -> None:
    """F-001/F-007/F-009/Cycle-2 F-001 regression: warm terra thread resets once to 'default', then omits."""
    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(st.MODEL_SERVICE_TIERS_ENV, raising=False)
    drv, _ = _boot_driver("gpt-6.1-terra", "priority")

    t1 = json.loads(drv.encode_turn("T1", {"model": "gpt-6.1-terra", "effort": "low", "env": {}}).decode("utf-8"))
    assert t1["params"]["serviceTier"] == "fast"
    _complete_turn(drv, "trn-1")

    if env_key is not None and env_val is not None:
        monkeypatch.setenv(env_key, env_val)
    ctx2 = {"model": "gpt-6.1-terra", "effort": "low", "env": {}, **turn2_ctx_extra}
    t2 = json.loads(drv.encode_turn("T2", ctx2).decode("utf-8"))
    assert t2["params"]["serviceTier"] == "default"
    assert drv.protocol_state.requested_service_tier is None
    _complete_turn(drv, "trn-2")

    t3 = json.loads(drv.encode_turn("T3", ctx2).decode("utf-8"))
    assert "serviceTier" not in t3["params"]


def test_fresh_driver_boot_under_daemon_kill_switch_ignores_ctx_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-027 regression: fresh thread/start and turn/start omit serviceTier when daemon=0 even if ctx.env='1'."""
    monkeypatch.setenv(st.SERVICE_TIER_ENABLED_ENV, "0")
    drv = CodexAppServerV2Driver()
    handle = _MockHandle([
        {"id": 1, "result": {"userAgent": "codex/0.173.0"}},
        {"id": 2, "result": {"thread": {"id": "thr-off"}, "model": "gpt-6.1-terra", "serviceTier": "default"}},
    ])
    assert drv.run_handshake(handle) is True
    ctx = {"model": "gpt-6.1-terra", "cwd": "/tmp/zc", "review_profile": "standard", "env": {st.SERVICE_TIER_ENABLED_ENV: "1"}}
    assert drv.prepare_turn(handle, ctx) is True
    assert "serviceTier" not in handle.written[2]["params"]
    turn = json.loads(drv.encode_turn("PING", ctx).decode("utf-8"))
    assert "serviceTier" not in turn["params"]


def test_direct_fsm_enforces_daemon_kill_switch_on_thread_and_warm_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-011 defense-in-depth: direct FSM START_THREAD/START_TURN enforce daemon=0 even without driver enrich."""
    ev = fsm.EventKind
    monkeypatch.setenv(st.SERVICE_TIER_ENABLED_ENV, "0")
    s, _ = fsm.transition(fsm.ProtocolState(), fsm.ProtocolEvent(ev.START_INITIALIZE))
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": 1, "result": {"userAgent": "codex/0.173.0"}}, s.epoch))
    s, thr_fx = fsm.transition(s, fsm.ProtocolEvent(ev.START_THREAD, {"model": "gpt-6.1-terra", "service_tier": "fast"}))
    assert "serviceTier" not in cast(dict[str, Any], thr_fx[0].payload["params"])
    assert s.requested_service_tier is None

    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    s2, _ = fsm.transition(fsm.ProtocolState(), fsm.ProtocolEvent(ev.START_INITIALIZE))
    s2, _ = fsm.transition(s2, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": 1, "result": {"userAgent": "codex/0.173.0"}}, s2.epoch))
    s2, _ = fsm.transition(s2, fsm.ProtocolEvent(ev.START_THREAD, {"model": "gpt-6.1-terra", "service_tier": "fast"}))
    s2, _ = fsm.transition(s2, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": s2.pending_request_id, "result": {"thread": {"id": "thr-k"}}}, s2.epoch))
    monkeypatch.setenv(st.SERVICE_TIER_ENABLED_ENV, "0")
    s2, turn_fx = fsm.transition(s2, fsm.ProtocolEvent(ev.START_TURN, {"prompt": "hi", "model": "gpt-6.1-terra", "service_tier": "fast"}))
    assert cast(dict[str, Any], turn_fx[0].payload["params"])["serviceTier"] == "default"
    assert s2.requested_service_tier is None
