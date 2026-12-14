"""W02 A: timing, resolved usage, req_id и существующие storage-контракты."""

from __future__ import annotations

import ast
import importlib
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "bridges" / "agy-bridge"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(BRIDGE) not in sys.path:
    sys.path.append(str(BRIDGE))

timing = importlib.import_module("agy_runtime.turn_usage_finalize")
failure = importlib.import_module("agy_runtime.lossless_failure_bridge")


def _run(started: object = 100.0) -> SimpleNamespace:
    return SimpleNamespace(
        started=started, model="test-model", req_id="request-1",
        turn_id="turn-1", stream_chunks=2,
    )


def _tree(relative: str) -> ast.Module:
    return ast.parse((BRIDGE / relative).read_text(encoding="utf-8"))


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    return node.func.attr if isinstance(node.func, ast.Attribute) else ""


def test_poc_and_direct_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timing, "bridge_telemetry_enabled", lambda: False)
    run = _run()
    out: dict[str, object] = {"state": "done", "rc": 0, "duration_s": 47.5}
    assert timing._build_agy_event(run, out, clock=lambda: 101.2)["total_ms"] == 1200.0
    assert not timing.ensure_drained_before_usage(
        run, out, drain_max_s=0.0, enabled=False, clock=lambda: 101.2,
    )
    assert out["turn_wall_ms"] == 1200
    assert out["cli_cumulative_s"] == 47.5
    assert out["duration_s"] == 47.5

    def unexpected_clock() -> float:
        pytest.fail("Сохранённый timing должен использоваться без нового измерения")

    event = timing._build_agy_event(run, out, clock=unexpected_clock)
    assert event["total_ms"] == 1200.0
    assert event["model"] == "test-model"


def test_two_turns_have_independent_wall_clock() -> None:
    first = timing.compute_turn_timing(_run(100.0), {"duration_s": 10.0}, clock=lambda: 102.0)
    second = timing.compute_turn_timing(_run(200.0), {"duration_s": 47.5}, clock=lambda: 201.2)
    assert first == (2000, 10.0)
    assert second == (1200, 47.5)


@pytest.mark.parametrize(
    "invalid", [None, True, False, float("nan"), float("inf"), -float("inf"), "100", 10**400],
)
def test_invalid_started(invalid: object) -> None:
    assert timing.compute_turn_timing(_run(invalid), {}, clock=lambda: 101.2) == (0, None)


@pytest.mark.parametrize(
    "invalid", [None, True, False, float("nan"), float("inf"), -float("inf"), "101", 10**400],
)
def test_invalid_clock(invalid: object) -> None:
    assert timing.compute_turn_timing(_run(), {}, clock=lambda: invalid) == (0, None)


@pytest.mark.parametrize(
    "invalid", [None, True, False, float("nan"), float("inf"), -float("inf"), -1.0, "47.5", 10**400],
)
def test_invalid_cli_duration(invalid: object) -> None:
    out = {"duration_s": invalid}
    assert timing.compute_turn_timing(_run(), out, clock=lambda: 101.2) == (1200, None)
    assert out["duration_s"] is invalid


@pytest.mark.parametrize(
    ("started", "now", "expected"),
    [(100.0, 99.0, 0), (100.0, 100.0, 0), (100.0, 101.2, 1200), (None, 101.2, 0)],
)
def test_wall_boundaries(started: object, now: float, expected: int) -> None:
    run = _run(started)
    assert timing.compute_turn_timing(run, {"duration_s": 0}, clock=lambda: now) == (expected, 0.0)
    assert timing._build_agy_event(run, {}, clock=lambda: now)["total_ms"] == float(expected)


def test_arithmetic_overflow_is_invalid() -> None:
    assert timing.compute_turn_timing(_run(-1e308), {}, clock=lambda: 1e308) == (0, None)
    assert timing.compute_turn_timing(_run(0.0), {}, clock=lambda: 1e308) == (0, None)


@pytest.mark.parametrize("cached", [None, True, False, -1, 1200.0, float("nan"), "1200"])
def test_invalid_snapshot_recomputed(cached: object) -> None:
    event = timing._build_agy_event(
        _run(), {"turn_wall_ms": cached, "duration_s": 47.5}, clock=lambda: 101.2,
    )
    assert event["total_ms"] == 1200.0


def test_zero_snapshot_is_preserved() -> None:
    event = timing._build_agy_event(_run(), {"turn_wall_ms": 0}, clock=lambda: 999.0)
    assert event["total_ms"] == 0.0


@pytest.mark.parametrize(
    ("out", "expected"),
    [
        (None, "turn_wall_ms=0 cli_cumulative_s=none"),
        ({}, "turn_wall_ms=0 cli_cumulative_s=none"),
        ({"turn_wall_ms": 1200, "cli_cumulative_s": None}, "turn_wall_ms=1200 cli_cumulative_s=none"),
        ({"turn_wall_ms": 1200, "cli_cumulative_s": 47.5}, "turn_wall_ms=1200 cli_cumulative_s=47.500"),
        ({"cli_cumulative_s": 0}, "turn_wall_ms=0 cli_cumulative_s=0.000"),
        ({"turn_wall_ms": True, "cli_cumulative_s": True}, "turn_wall_ms=0 cli_cumulative_s=none"),
        ({"cli_cumulative_s": -1}, "turn_wall_ms=0 cli_cumulative_s=none"),
        ({"cli_cumulative_s": float("nan")}, "turn_wall_ms=0 cli_cumulative_s=none"),
        ({"cli_cumulative_s": float("inf")}, "turn_wall_ms=0 cli_cumulative_s=none"),
    ],
)
def test_timing_log(out: Mapping[str, object] | None, expected: str) -> None:
    assert timing.format_turn_timing_fields(out) == expected


def test_drain_snapshot_attach_emit_order(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    run = _run()
    out: dict[str, object] = {"tool_turn_stop": True, "duration_s": 47.5}

    def drain(timeout: float) -> list[object]:
        assert timeout >= 0
        order.append("drain")
        return ["tail-event"]

    def attach() -> None:
        assert out["turn_wall_ms"] == 1200
        assert out["cli_cumulative_s"] == 47.5
        assert out["retained_events"] == ["tail-event"]
        order.append("attach")
        out["usage_resolved"] = {
            "wire": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        }

    def emit(event_run: object, event_out: Mapping[str, object]) -> bool:
        order.append("emit")
        event = timing._build_agy_event(event_run, event_out)
        assert event["prompt_tokens"] == 7
        assert event["completion_tokens"] == 3
        assert event["total_ms"] == 1200.0
        return True

    run.terminal_drain = drain
    monkeypatch.setattr(timing, "emit_agy_turn_telemetry", emit)
    assert timing.ensure_drained_before_usage(
        run, out, drain_max_s=0.5, before_emit=attach, clock=lambda: 101.2,
    )
    assert order == ["drain", "attach", "emit"]
    assert out["duration_s"] == 47.5


def test_emitter_failure_remains_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_emitter() -> object:
        raise RuntimeError("unavailable")

    monkeypatch.setattr(timing, "bridge_telemetry_enabled", lambda: True)
    monkeypatch.setattr(timing, "_agy_emitter", broken_emitter)
    out: dict[str, object] = {}
    assert not timing.ensure_drained_before_usage(_run(), out, drain_max_s=0, clock=lambda: 101.2)
    assert out["turn_wall_ms"] == 1200


def test_req_id_precedence_and_none() -> None:
    run = SimpleNamespace(
        req_id="ingress", request_id="legacy", _request_id="private",
        _lossless_options=SimpleNamespace(request_id="options"),
    )
    assert failure._resolve_req_id(run, "explicit") == "explicit"
    assert failure._resolve_req_id(run, "") == "ingress"
    run.req_id = None
    assert failure._resolve_req_id(run, "") == "legacy"
    run.request_id = None
    assert failure._resolve_req_id(run, "") == "private"
    run._request_id = None
    assert failure._resolve_req_id(run, "") == "options"
    run._lossless_options.request_id = None
    assert failure._resolve_req_id(run, "") == "unknown"


@pytest.mark.parametrize(
    ("filename", "callee", "expected"),
    [
        ("agy_runtime/sse_body_runner.py", "build_final_outcome", "str(self.s.ctx.get('req_id') or '')"),
        ("agy_runtime/sse_stream_helpers.py", "TerminalErrorRecord", "str(self.ctx.get('req_id') or '')"),
    ],
)
def test_sse_req_id_wiring(filename: str, callee: str, expected: str) -> None:
    calls = [
        node for node in ast.walk(_tree(filename))
        if isinstance(node, ast.Call) and _call_name(node) == callee
    ]
    assert calls
    for call in calls:
        value = next(keyword.value for keyword in call.keywords if keyword.arg == "req_id")
        assert ast.unparse(value) == expected


def test_server_model_callback_and_done_wiring() -> None:
    tree = _tree("server.py")
    run = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Run")
    init = next(node for node in run.body if isinstance(node, ast.FunctionDef) and node.name == "__init__")
    assert any(
        isinstance(node, ast.Assign) and ast.unparse(node) == "self.model = model"
        for node in ast.walk(init)
    )
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node) == "ensure_drained_before_usage"
    ]
    assert len(calls) == 1
    callback = next(keyword.value for keyword in calls[0].keywords if keyword.arg == "before_emit")
    assert ast.unparse(callback) == "lambda: self._attach_resolved_usage(run, out, model)"
    source = (BRIDGE / "server.py").read_text(encoding="utf-8")
    assert "                    self._attach_resolved_usage(run, out, model)\n" not in source
    done = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_log_done")
    fields = [
        node for node in ast.walk(done)
        if isinstance(node, ast.Call) and _call_name(node) == "format_turn_timing_fields"
    ]
    assert len(fields) == 1
    assert ast.unparse(fields[0]) == "_u_fin.format_turn_timing_fields(out)"


def test_event_keeps_existing_storage_allowlist() -> None:
    out: dict[str, object] = {
        "state": "done", "rc": 0, "duration_s": 47.5,
        "turn_wall_ms": 1200, "cli_cumulative_s": 47.5,
        "usage_resolved": {
            "wire": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        },
    }
    event = cast("dict[str, object]", timing._build_agy_event(_run(), out))
    assert set(event) == {
        "request_id", "turn_id", "model", "backend_id", "route_mode", "bridge_source",
        "status_code", "error_type", "total_ms", "stream_chunks", "response_bytes",
        "prompt_tokens", "completion_tokens", "cached_tokens", "total_tokens", "usage_present",
    }
    assert event["total_ms"] == 1200.0


def test_existing_storage_45_18_contracts() -> None:
    """Повторно исполняет штатные storage-контракты, без создания собственной схемы."""
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q",
            "tests/test_telemetry_contracts_v1.py",
            "tests/test_telemetry_migration.py",
        ],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
