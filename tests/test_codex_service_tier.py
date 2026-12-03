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
        if not self._responses:
            return None
        return _Line(json.dumps(self._responses.pop(0)))


def test_default_policy_enables_fast_only_for_terra() -> None:
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env={}) == "fast"
    assert st.resolve_codex_service_tier("  GPT-6.1-TERRA  ", env={}) == "fast"
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env={}) is None
    assert st.resolve_codex_service_tier("gpt-6.2-sol", env={}) is None
    assert st.resolve_codex_service_tier("default", env={}) is None
    assert st.resolve_codex_service_tier(None, env={}) is None


@pytest.mark.parametrize("raw", ["0", "false", "FALSE", "no", "off", "disabled"])
def test_kill_switch_disables_all_default_service_tiers(raw: str) -> None:
    env = {st.SERVICE_TIER_ENABLED_ENV: raw}
    assert st.is_service_tier_enabled(env) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) is None


def test_env_model_overrides_and_invalid_tier_fail_closed() -> None:
    assert st.resolve_codex_service_tier(
        "gpt-6.1-terra", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-terra=default"}
    ) is None
    assert st.resolve_codex_service_tier(
        "gpt-6.1-terra", env={st.MODEL_SERVICE_TIERS_ENV: "off"}
    ) is None
    assert st.resolve_codex_service_tier(
        "gpt-6.1-terra", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-terra=priority"}
    ) == "priority"
    assert st.resolve_codex_service_tier(
        "gpt-6.1-sol", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-sol=fast"}
    ) == "fast"
    # Unknown tier like 'flex' (HTTP 400 upstream) must be ignored fail-closed.
    assert st.resolve_codex_service_tier(
        "gpt-6.1-sol", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-sol=flex"}
    ) is None
    assert st.resolve_codex_service_tier(
        "gpt-6.1-terra", env={st.MODEL_SERVICE_TIERS_ENV: "gpt-6.1-terra=flex"}
    ) == "fast"


def test_explicit_override_and_empty_ctx_env_preserve_daemon_kill_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert st.resolve_codex_service_tier("gpt-6.1-terra", explicit="default", env={}) is None
    assert st.resolve_codex_service_tier(
        "gpt-6.1-sol", explicit="fast", env={st.SERVICE_TIER_ENABLED_ENV: "0"}
    ) == "fast"

    monkeypatch.setenv(st.SERVICE_TIER_ENABLED_ENV, "0")
    assert st.effective_env_for_service_tier({}) is None
    assert st.effective_env_for_service_tier({"PATH": "/usr/bin"}) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=st.effective_env_for_service_tier({})) is None

    merged = st.effective_env_for_service_tier({st.SERVICE_TIER_ENABLED_ENV: "1"})
    assert merged is not None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=merged) == "fast"


def test_fsm_emits_service_tier_records_actual_and_resets_on_model_switch() -> None:
    ev, ph = fsm.EventKind, fsm.ProtocolPhase
    s, _ = fsm.transition(fsm.ProtocolState(), fsm.ProtocolEvent(ev.START_INITIALIZE))
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": 1, "result": {"userAgent": "codex/0.173.0"}}, s.epoch))
    tp = {"model": "gpt-6.1-terra", "cwd": "/tmp/zc", "zero_canon": True, "service_tier": "fast"}
    s, thr_fx = fsm.transition(s, fsm.ProtocolEvent(ev.START_THREAD, tp))
    assert cast(dict[str, Any], thr_fx[0].payload["params"])["serviceTier"] == "fast"
    assert s.requested_service_tier == "fast"

    th_ok = {"thread": {"id": "thr-terra"}, "model": "gpt-6.1-terra", "serviceTier": "priority"}
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": s.pending_request_id, "result": th_ok}, s.epoch))
    assert s.phase is ph.THREAD_READY and s.actual_service_tier == "priority"

    up = {"prompt": "PING", "model": "gpt-6.1-terra", "effort": "low", "service_tier": "fast"}
    s, turn_fx = fsm.transition(s, fsm.ProtocolEvent(ev.START_TURN, up))
    assert cast(dict[str, Any], turn_fx[0].payload["params"])["serviceTier"] == "fast"
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, {"id": s.pending_request_id, "result": {"turn": {"id": "trn-1"}}}, s.epoch))
    done = {"method": "turn/completed", "params": {"threadId": "thr-terra", "turn": {"id": "trn-1", "status": "completed"}}}
    s, _ = fsm.transition(s, fsm.ProtocolEvent(ev.SERVER_FRAME, done, s.epoch))
    assert s.phase is ph.COMPLETED

    # Switching model on same thread from fast terra to default sol sends explicit "default" reset.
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


def test_driver_v2_wires_fast_for_terra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(st.MODEL_SERVICE_TIERS_ENV, raising=False)
    drv, handle = _boot_driver("gpt-6.1-terra", "priority")
    assert handle.written[2]["params"]["serviceTier"] == "fast"
    assert drv.protocol_state.actual_service_tier == "priority"
    turn = json.loads(drv.encode_turn("PING", {"model": "gpt-6.1-terra", "effort": "low", "env": {}}).decode("utf-8"))
    assert turn["params"]["serviceTier"] == "fast"


def test_driver_v2_omits_service_tier_for_sol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(st.MODEL_SERVICE_TIERS_ENV, raising=False)
    drv, handle = _boot_driver("gpt-6.1-sol", "default")
    assert "serviceTier" not in handle.written[2]["params"]
    assert drv.protocol_state.actual_service_tier == "default"
    turn = json.loads(drv.encode_turn("PING", {"model": "gpt-6.1-sol", "effort": "high", "env": {}}).decode("utf-8"))
    assert "serviceTier" not in turn["params"]


def test_driver_v2_respects_kill_switch_with_empty_ctx_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(st.SERVICE_TIER_ENABLED_ENV, "0")
    drv, handle = _boot_driver("gpt-6.1-terra", "default")
    assert "serviceTier" not in handle.written[2]["params"]
    turn = json.loads(drv.encode_turn("PING", {"model": "gpt-6.1-terra", "effort": "low", "env": {}}).decode("utf-8"))
    assert "serviceTier" not in turn["params"]
