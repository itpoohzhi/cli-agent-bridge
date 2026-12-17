"""L1/L2: ступенчатое восстановление terminal usage и quota-hook (REQ-003/REQ-004, AD-003, F-020)."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_AGY_DIR = str(_ROOT / "bridges" / "agy-bridge")
for _p in (str(_ROOT), _AGY_DIR):
    if _p not in sys.path:
        sys.path.append(_p)

from agy_runtime import auth_generation as ag  # noqa: E402
from agy_runtime import turn_usage_finalize as tuf  # noqa: E402
from agy_runtime.sse_stream_helpers import SseStreamSession  # noqa: E402

_CID = "bbdb91e5"
_WIRE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
_INTERRUPTED = "The stream was interrupted. Please continue the task you were working on."
_ZERO = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def _snap(last: tuple[int, int, int | None, int] | None = None) -> Any:
    return NS(
        last_step_usage=last, turn_output_tokens_sum=0, observed_planner_steps=int(last is not None),
        observed_planner_steps_saturated=False, completeness=False, invalid_records_count=0,
    )


def _run(last: tuple[int, int, int | None, int] | None = None, base: int = 0, tx: Path | None = None) -> Any:
    tail = NS(base_idx=base, _transcript_file=lambda: tx)
    return NS(usage_snapshot=lambda: _snap(last), _tail=tail, clean_home="")


class _Stream:
    """Минимальный дубль SseStreamSession для emit_terminal_chunk."""

    def __init__(self, ctx: dict[str, Any] | None = None, run: Any = None, payload: Any = None) -> None:
        self.ctx = ctx or {}
        self.logs: list[str] = []
        self.frames: list[dict[str, Any]] = []
        self.handler = NS(_usage_payload=lambda *_a: payload or {}, _metric_run=run)
        self.hooks = (lambda *_a, **_k: False, self.logs.append, lambda: "stop")

    def chunk(self, delta: dict[str, Any], finish: Any = None, **extras: Any) -> str:
        return json.dumps({"delta": delta, "finish": finish, **extras})

    def flush_compaction_guard(self) -> bool:
        return True

    def emit(self, data: str) -> bool:
        self.frames.append(json.loads(data))
        return True


def _emit(stream: _Stream, out: dict[str, Any] | None = None, cid: str = "") -> dict[str, Any]:
    assert tuf.emit_terminal_chunk(stream, "stop", cid, out) is True
    return stream.frames[-1]


def _tier(stream: _Stream) -> str:
    return next(m for m in stream.logs if "terminal_usage_source=" in m).split("terminal_usage_source=")[1].split()[0]


def _resolved(wire: dict[str, int]) -> dict[str, Any]:
    return {"usage_resolved": {"wire": wire, "emit_wire_usage": True}}


def _transcript(tmp_path: Path, idx: int = 4) -> Path:
    path = tmp_path / "transcript.jsonl"
    rec = {"type": "PLANNER_RESPONSE", "step_index": idx, "input_tokens": 50, "output_tokens": 7}
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    return path


def test_tier1_wire_resolved_from_usage_resolved() -> None:
    stream = _Stream(run=_run((3, 99, None, 9)))
    frame = _emit(stream, _resolved(_WIRE), _CID)
    assert frame["usage"]["prompt_tokens"] == 10 and frame["usage"]["completion_tokens"] == 5
    assert frame["conversation_id"] == _CID and frame["finish"] == "stop" and frame["delta"] == {}
    assert _tier(stream) == "wire_resolved"


def test_tier1_wire_resolved_from_handler_payload() -> None:
    stream = _Stream(payload=dict(_WIRE))
    frame = _emit(stream, {"usage": {"prompt_tokens": 1}})
    assert frame["usage"]["total_tokens"] == 15 and _tier(stream) == "wire_resolved"


def test_tier2_snapshot_beats_transcript_and_carry_forward(tmp_path: Path) -> None:
    stream = _Stream(run=_run((3, 100, None, 20), base=2, tx=_transcript(tmp_path)))
    frame = _emit(stream, {"usage": {"input_tokens": 1}}, _CID)
    assert (frame["usage"]["prompt_tokens"], frame["usage"]["completion_tokens"]) == (100, 20)
    assert _tier(stream) == "snapshot"


def test_tier2_snapshot_uses_steps_at_or_above_base_idx() -> None:
    run = _run(None, base=5)
    run.usage_snapshot = lambda: NS(**{**vars(_snap()), "steps": [(4, 900, None, 90), (6, 70, None, 8)]})
    stream = _Stream(run=run)
    frame = _emit(stream)
    assert (frame["usage"]["prompt_tokens"], frame["usage"]["completion_tokens"]) == (70, 8)
    assert _tier(stream) == "snapshot"


def test_tier3_transcript_recovery(tmp_path: Path) -> None:
    stream = _Stream(run=_run(None, tx=_transcript(tmp_path)))
    frame = _emit(stream, {"usage": {"input_tokens": 1}}, _CID)
    assert (frame["usage"]["prompt_tokens"], frame["usage"]["completion_tokens"]) == (50, 7)
    assert _tier(stream) == "transcript"


def test_tier3_skipped_without_cid(tmp_path: Path) -> None:
    stream = _Stream(run=_run(None, tx=_transcript(tmp_path)))
    frame = _emit(stream)
    assert "usage" not in frame and _tier(stream) == "omitted"


def test_tier4_carry_forward_from_stale_snapshot_step() -> None:
    stream = _Stream(run=_run((1, 100, None, 20), base=5))
    frame = _emit(stream)
    assert frame["usage"] == {"prompt_tokens": 100, "completion_tokens": 0, "total_tokens": 100}
    assert _tier(stream) == "carry_forward"


def test_tier4_carry_forward_from_out_usage() -> None:
    stream = _Stream(run=_run(None))
    frame = _emit(stream, {"usage": {"input_tokens": 40, "output_tokens": 9}})
    assert frame["usage"] == {"prompt_tokens": 40, "completion_tokens": 0, "total_tokens": 40}
    assert _tier(stream) == "carry_forward"


def test_tier5_omitted_never_emits_zero_usage() -> None:
    payload = {**_ZERO, "x_bridge_loss": {"truncated": True}}
    for out in ({}, _resolved(_ZERO), {"usage": dict(_ZERO)}):
        stream = _Stream(run=_run(None), payload=payload)
        frame = _emit(stream, out, _CID)
        assert "usage" not in frame
        assert _tier(stream) == "omitted"


def test_zero_snapshot_step_is_not_emitted() -> None:
    stream = _Stream(run=_run((3, 0, None, 0)))
    assert "usage" not in _emit(stream)
    assert _tier(stream) == "omitted"


def test_tier_log_falls_back_to_logger(caplog: pytest.LogCaptureFixture) -> None:
    stream = _Stream()
    stream.hooks = ()
    with caplog.at_level(logging.INFO, logger=tuf.__name__):
        _ = _emit(stream, _resolved(_WIRE))
    assert "terminal_usage_source=wire_resolved" in caplog.text


def test_emit_uses_stream_ctx_when_out_is_missing() -> None:
    stream = _Stream(ctx=_resolved(_WIRE))
    assert _emit(stream)["usage"]["prompt_tokens"] == 10


def _session(run: Any, wire: list[str], logs: list[str], reason: str = "stop") -> SseStreamSession:
    handler = NS(
        wfile=None, send_response=lambda *_a: None, send_header=lambda *_a: None, end_headers=lambda: None,
        _arm_flush_window=lambda _c: None, _graceful_notice=lambda r, _l: f"[graceful:{r}]",
        _usage_payload=lambda *_a: {}, close_connection=False, _metric_run=run,
        _emit=lambda data: wire.append(data) or True, _error_body=lambda out, _e: out.get("error"),
    )
    hooks = (lambda _k, default=False: True, logs.append, lambda: reason)
    return SseStreamSession(handler, {"model": "m"}, hooks)


def _frames(wire: list[str]) -> list[dict[str, Any]]:
    return [json.loads(w[6:]) for w in wire if w.startswith("data: {")]


def _finish_frame(wire: list[str]) -> dict[str, Any]:
    return next(f for f in _frames(wire) if f["choices"][0]["finish_reason"])


def test_flush_partial_timeout_emits_positive_usage_and_keeps_finish_reason() -> None:
    wire: list[str] = []
    logs: list[str] = []
    session = _session(_run(None), wire, logs, reason="length")
    assert session.on_text("partial") is True
    out = {"state": "timeout", "conversation_id": _CID, **_resolved(_WIRE)}
    session.finalize_timeout(out)
    frame = _finish_frame(wire)
    assert frame["choices"][0]["finish_reason"] == "length"
    assert frame["usage"]["prompt_tokens"] == 10 and frame["conversation_id"] == _CID
    assert wire[-1] == "data: [DONE]\n\n" and any("terminal_usage_source=wire_resolved" in m for m in logs)


def test_flush_partial_timeout_snapshot_tier() -> None:
    wire: list[str] = []
    session = _session(_run((2, 60, None, 6)), wire, [])
    assert session.on_text("partial") is True
    session.finalize_timeout({"state": "idle_timeout", "conversation_id": _CID})
    usage = _finish_frame(wire)["usage"]
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (60, 6)


def test_close_interrupted_emits_positive_usage() -> None:
    wire: list[str] = []
    logs: list[str] = []
    session = _session(_run((2, 60, None, 6)), wire, logs)
    assert session.on_text("partial") is True
    out = {"state": "agy_error", "err": _INTERRUPTED, "conversation_id": _CID}
    session.close_interrupted(out)
    frame = _finish_frame(wire)
    assert frame["choices"][0]["finish_reason"] == "length"
    assert frame["usage"]["prompt_tokens"] == 60
    assert out["graceful_done"] is True and any("terminal_usage_source=snapshot" in m for m in logs)


def test_close_interrupted_without_usage_omits_usage_key() -> None:
    wire: list[str] = []
    session = _session(_run(None), wire, [])
    assert session.on_text("partial") is True
    session.close_interrupted({"state": "agy_error", "err": _INTERRUPTED, "conversation_id": _CID})
    assert "usage" not in _finish_frame(wire)


def _boom() -> Any:
    raise RuntimeError("usage_snapshot boom")


def _broken_run() -> Any:
    return NS(**{**vars(_run(None)), "usage_snapshot": _boom})


def _close_broken(kind: str, out: dict[str, Any]) -> tuple[list[str], list[str]]:
    wire, logs = list[str](), list[str]()
    session = _session(_broken_run(), wire, logs)
    assert session.on_text("partial") is True
    state = {"state": "timeout"} if kind == "timeout" else {"state": "agy_error", "err": _INTERRUPTED}
    (session.finalize_timeout if kind == "timeout" else session.close_interrupted)({**state, "conversation_id": _CID, **out})
    assert wire[-1] == "data: [DONE]\n\n"
    return wire, logs


@pytest.mark.parametrize("kind", ["timeout", "interrupted"])
@pytest.mark.parametrize(("out", "prompt", "tier"), [(_resolved(_WIRE), 10, "wire_resolved"), ({}, None, "omitted")])
def test_graceful_close_survives_snapshot_failure(kind: str, out: dict[str, Any], prompt: int | None, tier: str) -> None:
    wire, logs = _close_broken(kind, out)
    frame = _finish_frame(wire)
    assert (frame.get("usage") or {}).get("prompt_tokens") == prompt and ("usage" in frame) == (prompt is not None)
    assert frame["conversation_id"] == _CID and any(f"terminal_usage_source={tier}" in m for m in logs)


def test_wire_resolved_tier_does_not_touch_snapshot() -> None:
    calls: list[str] = []
    run = NS(**{**vars(_run(None)), "usage_snapshot": lambda: calls.append("snapshot")})
    assert _emit(_Stream(run=run), _resolved(_WIRE))["usage"]["prompt_tokens"] == 10 and calls == []


def test_snapshot_failure_falls_through_to_carry_forward() -> None:
    stream = _Stream(run=_broken_run())
    assert _emit(stream, {"usage": {"input_tokens": 40}})["usage"]["prompt_tokens"] == 40 and _tier(stream) == "carry_forward"


@pytest.fixture
def _quota_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    monkeypatch.setenv("AGY_AUTH_QUOTA_BUMP_COOLDOWN_S", "0")
    ag.reset_auth_generation_state()
    yield str(tmp_path)  # type: ignore[misc]
    ag.reset_auth_generation_state()


@pytest.mark.parametrize(
    "out",
    [{"state": "capacity_exhausted"}, {"state": "agy_error", "err": "Individual quota reached for account"}],
)
def test_ensure_drained_bumps_epoch_on_quota(out: dict[str, Any], _quota_env: str) -> None:
    run = NS(clean_home=_quota_env)
    before = ag.current_auth_epoch()
    _ = tuf.ensure_drained_before_usage(run, out, drain_max_s=0.0)
    assert ag.current_auth_epoch() == before + 1


def test_ensure_drained_does_not_bump_on_done_turn(_quota_env: str) -> None:
    run = NS(clean_home=_quota_env)
    out = {"state": "done", "rc": 0, "tool_turn_stop": True}
    assert tuf.ensure_drained_before_usage(run, out, drain_max_s=0.0) is True
    assert ag.current_auth_epoch() == 0
    _ = tuf.ensure_drained_before_usage(run, {"state": "done", "rc": 0}, drain_max_s=0.0)
    assert ag.current_auth_epoch() == 0 and os.path.isdir(_quota_env)


def test_ensure_drained_notes_outcome_even_when_not_early(_quota_env: str) -> None:
    out = {"state": "capacity_exhausted", "tool_turn_stop": False}
    assert tuf.ensure_drained_before_usage(NS(clean_home=_quota_env), out, drain_max_s=0.0) is False
    assert ag.current_auth_epoch() == 1
