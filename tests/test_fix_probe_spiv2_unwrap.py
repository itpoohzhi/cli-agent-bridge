"""Regression tests for PROBE slot recovery/failure and SPI v2 TurnResultV1Ext unwrap."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.backend_adapter import TurnEvent, TurnResult, Usage
from core.http_post_routing import PostRoute, _penalty_allowed
from core.quarantine_machine import QuarantineConfig
from core.quarantine_v2_adapter import QuarantineV2Tracker
from core.quarantine_v2_config import QuarantineV2Settings
from core.spi_v2_models import TurnResultV1Ext
from core.tool_emulation import finalize_turn
from core.turn_dispatch import dispatch_turn


def _make_v2_tracker(tmp_path: Path, now_box: list[float]) -> QuarantineV2Tracker:
    state_dir = tmp_path / "qv2"
    state_dir.mkdir(parents=True, exist_ok=True)
    he = state_dir / "hard-exclude.json"
    he.write_text(json.dumps({"version": 1, "entries": {}}), encoding="utf-8")
    cfg = QuarantineConfig(
        MODE="enforcing",
        STORM_N=2,
        LANDING_DELAY_SECONDS=1,
        BACKOFF_BASE_SECONDS=10,
        BACKOFF_CAP_SECONDS=60,
        HEALTHY_STREAK_REQUIRED=2,
        PROBE_LOCK_SECONDS=30,
    )
    settings = QuarantineV2Settings(
        state_dir=state_dir,
        hard_exclude_path=he,
        model_notes_path=None,
        default_transport="agy",
        tick_interval_s=30.0,
        gc_interval_s=300.0,
        cfg=cfg,
    )
    return QuarantineV2Tracker(settings, clock=lambda: now_box[0])


def _enter_probe(tracker: QuarantineV2Tracker, now_box: list[float], model: str = "gemini-4-neon") -> None:
    tracker.record_start_failure(model, "http_503")
    tracker.record_start_failure(model, "http_503")
    now_box[0] += 2.0
    tracker.tick_now()
    assert tracker.get_model_status(model)["state"] == "QUARANTINE"
    now_box[0] += 15.0
    tracker.tick_now()
    st_probe = tracker.get_model_status(model)
    assert st_probe["state"] == "PROBE"
    assert st_probe["is_penalized"] is True


def _make_route(tracker: QuarantineV2Tracker, sent: list[tuple[int, dict]], model: str = "gemini-4-neon") -> PostRoute:
    handler = SimpleNamespace(_send=lambda code, body, extra_headers=None: sent.append((code, body)))
    host = SimpleNamespace(_PENALTY_TRACKER=tracker)
    ingress = SimpleNamespace(host=host, handler=handler, provider_id=None)
    return PostRoute(ingress, {"model": model}, model, model, 13)


def test_probe_acquires_single_slot_and_recovers_to_live(tmp_path: Path) -> None:
    now_box = [1000.0]
    tracker = _make_v2_tracker(tmp_path, now_box)
    _enter_probe(tracker, now_box)

    sent: list[tuple[int, dict]] = []
    route = _make_route(tracker, sent)

    # First request in PROBE acquires the exclusive probe slot
    assert _penalty_allowed(route, "gemini-4-neon") is True
    # Concurrent second request while probe lock is active must be rejected with 503
    assert _penalty_allowed(route, "gemini-4-neon") is False
    assert sent and sent[0][0] == 503

    # First probe succeeds -> stays PROBE (streak 1/2) and releases probe lock
    tracker.record_start_success("gemini-4-neon")
    assert tracker.get_model_status("gemini-4-neon")["state"] == "PROBE"
    # Second request acquires next probe slot and recovers PROBE -> LIVE (streak 2/2)
    assert _penalty_allowed(route, "gemini-4-neon") is True
    tracker.record_start_success("gemini-4-neon")
    st_live = tracker.get_model_status("gemini-4-neon")
    assert st_live["state"] == "LIVE"
    assert st_live["is_penalized"] is False


def test_probe_failure_records_probe_source_and_re_quarantines(tmp_path: Path) -> None:
    now_box = [2000.0]
    tracker = _make_v2_tracker(tmp_path, now_box)
    _enter_probe(tracker, now_box)

    sent: list[tuple[int, dict]] = []
    route = _make_route(tracker, sent)
    assert _penalty_allowed(route, "gemini-4-neon") is True

    # Failing while holding active probe lock transitions back to QUARANTINE
    penalized, _fails, _until = tracker.record_start_failure("gemini-4-neon", "http_503")
    assert penalized is True
    st = tracker.get_model_status("gemini-4-neon")
    assert st["state"] == "QUARANTINE"
    assert st["is_penalized"] is True


def _run_dispatch(return_value: object) -> dict:
    class _Adapter:
        id = "codex"
        kind = "stdio_resident"
        adapter_api = 2

        def execute_turn(self, turn: object, sse_writer: object = None) -> object:
            return return_value

    adapter = _Adapter()
    backends = SimpleNamespace(get=lambda name: adapter if name == "codex" else None, spi_v2_breaker=None)
    srv = SimpleNamespace(
        BACKENDS=backends,
        TURN_MANAGER=None,
        BRIDGE_SANITIZE_TOOL_CALLS=False,
        PassthroughLimits=SimpleNamespace(
            from_env=lambda: SimpleNamespace(invoke_normalization_enabled=False, repetition_guard_enabled=False)
        ),
        finalize_turn=finalize_turn,
        _log=lambda _msg: None,
        _client_gone=lambda _conn: False,
    )
    handler = SimpleNamespace(connection=None)
    ctx = {
        "backend": "codex",
        "model": "gpt-6.1-sol",
        "target_model": "gpt-6.1-sol",
        "prompt": "hi",
        "effort": "high",
        "effort_source": "request",
        "autonomy": "high",
        "autonomy_source": "request",
        "model_len": 11,
        "cwd": "",
        "fwd_env": {},
        "emulate_tools": False,
        "tool_schemas": {},
        "images": [],
        "rpc": {"system": "", "runnable": "hi", "items": []},
        "instr": (0, "-", 0),
        "route": "nokey",
        "key_hash": "",
        "tag": "test",
        "stream": False,
        "turn_id": "",
        "detach_on_disconnect": False,
        "managed_turn": None,
        "attached_existing": False,
    }
    with (
        patch("core.turn_dispatch._server_module", return_value=srv),
        patch.dict(os.environ, {"BRIDGE_SPI_V2_MODE": "enforce", "BRIDGE_ERROR_CODE_V2": "enforce"}),
        patch("core.turn_dispatch.spi_v2_dispatch", return_value=return_value),
    ):
        return dispatch_turn(handler, ctx, None, None)


def test_dispatch_turn_unwraps_spi_v2_turn_result_v1_ext() -> None:
    legacy = TurnResult(
        state="done",
        rc=0,
        text="OK",
        reasoning="",
        err="",
        usage=Usage(),
        tool_calls=(),
        events=(TurnEvent("content", "OK"),),
    )
    out = _run_dispatch(TurnResultV1Ext(legacy=legacy, adapter_api=2, v2_mapped=True))
    assert out["state"] == "done"
    assert out["rc"] == 0
    assert out["text"] == "OK"
    assert out["events"] == [("content", "OK")]


def test_dispatch_turn_passes_plain_turn_result_unchanged() -> None:
    legacy = TurnResult(
        state="done",
        rc=0,
        text="PLAIN",
        reasoning="",
        err="",
        usage=Usage(),
        tool_calls=(),
        events=(TurnEvent("content", "PLAIN"),),
    )
    out = _run_dispatch(legacy)
    assert out["state"] == "done"
    assert out["rc"] == 0
    assert out["text"] == "PLAIN"
    assert out["events"] == [("content", "PLAIN")]
