from __future__ import annotations

import ast
import importlib
import logging
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_BRIDGE_DIR = REPO_ROOT / "bridges" / "agy-bridge"
SERVER_PY = AGY_BRIDGE_DIR / "server.py"


def _ensure_import_paths() -> None:
    for candidate in (REPO_ROOT, AGY_BRIDGE_DIR):
        path_str = str(candidate)
        if path_str not in sys.path:
            sys.path.append(path_str)


def _import_module(name: str) -> ModuleType:
    _ensure_import_paths()
    return importlib.import_module(name)


def _find_midstream_resilience_path() -> Path:
    candidates = (
        AGY_BRIDGE_DIR / "agy_runtime" / "midstream_resilience.py",
        AGY_BRIDGE_DIR / "midstream_resilience.py",
        REPO_ROOT / "agy_runtime" / "midstream_resilience.py",
        REPO_ROOT / "core" / "midstream_resilience.py",
    )
    for path in candidates:
        if path.exists():
            return path
    raise FileNotFoundError("midstream_resilience.py not found in expected paths")


def _import_midstream_resilience() -> ModuleType:
    _ensure_import_paths()
    for module_name in (
        "agy_runtime.midstream_resilience",
        "midstream_resilience",
        "core.midstream_resilience",
    ):
        try:
            return importlib.import_module(module_name)
        except ModuleNotFoundError:
            continue
    raise ModuleNotFoundError("Unable to import midstream_resilience module")


def test_headers_map_to_stream_resilience_config() -> None:
    ingress = _import_module("agy_runtime.deadline_ingress")
    headers = {
        "X-First-Event-Timeout-Seconds": "840",
        "X-Timeout-Seconds": "420",
        "X-Watchdog-Cap-Seconds": "2400",
    }
    cfg = ingress.resolve_resilience_config(headers=headers, env={})

    assert cfg.first_event_timeout_s == 840.0
    assert cfg.pre_output_budget_s == 840.0
    assert cfg.idle_timeout_s == 420.0
    assert cfg.safety_cap_s == 2400.0


def test_legacy_first_event_alias_fallback_only() -> None:
    ingress = _import_module("agy_runtime.deadline_ingress")

    fallback_cfg = ingress.resolve_resilience_config(
        headers={},
        env={"BRIDGE_TIMEOUT_FIRST_EVENT_S": "720"},
    )
    assert fallback_cfg.first_event_timeout_s == 720.0
    assert fallback_cfg.pre_output_budget_s == 720.0

    primary_env_cfg = ingress.resolve_resilience_config(
        headers={},
        env={
            "BRIDGE_TIMEOUT_FIRST_EVENT_S": "720",
            "BRIDGE_STREAM_FIRST_EVENT_TIMEOUT_S": "840",
        },
    )
    assert primary_env_cfg.first_event_timeout_s == 840.0

    dynamic_cfg = ingress.resolve_resilience_config(
        headers={},
        env={"BRIDGE_TIMEOUT_FIRST_EVENT_S": "720"},
        dynamic_config={"first_event_timeout_s": 600.0},
    )
    assert dynamic_cfg.first_event_timeout_s == 600.0


def test_core_from_env_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    core_runtime = _import_module("core.stream_resilience_runtime")
    monkeypatch.delenv("BRIDGE_STREAM_FIRST_EVENT_TIMEOUT_S", raising=False)
    monkeypatch.delenv("BRIDGE_TIMEOUT_FIRST_EVENT_S", raising=False)

    baseline = core_runtime.StreamResilienceConfig.from_env()

    monkeypatch.setenv("BRIDGE_TIMEOUT_FIRST_EVENT_S", "777")
    after = core_runtime.StreamResilienceConfig.from_env()

    assert after.first_event_timeout_s == baseline.first_event_timeout_s
    assert after == baseline


def test_invalid_deadline_header_ignored_and_logged_without_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ingress = _import_module("agy_runtime.deadline_ingress")
    bad_first_event = "not-a-number-secret-999"
    bad_idle = "-50-secret-val"

    with caplog.at_level(logging.WARNING):
        cfg = ingress.resolve_resilience_config(
            headers={
                "X-First-Event-Timeout-Seconds": bad_first_event,
                "X-Timeout-Seconds": bad_idle,
            },
            env={"BRIDGE_STREAM_FIRST_EVENT_TIMEOUT_S": "500"},
        )

    assert cfg.first_event_timeout_s == 500.0
    assert "deadline_header_invalid" in caplog.text
    assert bad_first_event not in caplog.text
    assert bad_idle not in caplog.text


def test_health_fields_exposes_stream_deadlines_sources_and_path() -> None:
    ingress = _import_module("agy_runtime.deadline_ingress")
    fields = ingress.health_fields()

    assert "stream_deadlines" in fields
    stream_deadlines = fields["stream_deadlines"]
    assert isinstance(stream_deadlines, dict)
    assert "dynamic_config_path" in stream_deadlines
    assert "sources" in stream_deadlines
    assert isinstance(stream_deadlines["sources"], dict)
    assert stream_deadlines["sources"]


@pytest.mark.parametrize(
    "phase",
    ("first_event_timeout", "idle_timeout", "safety_cap"),
)
def test_timeout_error_body_phase_payload(phase: str) -> None:
    render = _import_module("agy_runtime.timeout_phase_render")
    body = render.timeout_error_body(
        timeout_phase=phase,
        message=f"stream expired in {phase}",
    )

    assert body["type"] == "timeout"
    assert body["code"] == 504
    assert body["timeout_phase"] == phase
    assert isinstance(body["message"], str) and body["message"]


def test_lossless_first_event_wait_not_cut_by_chunk_ack_timeout() -> None:
    ingress = _import_module("agy_runtime.deadline_ingress")
    cfg = ingress.resolve_resilience_config(
        headers={"X-First-Event-Timeout-Seconds": "840"},
        env={},
    )
    chunk_ack_timeout_s = 120.0

    for virtual_clock_s in (121.0, 240.0, 600.0, 839.0):
        effective_timeout = ingress.effective_lossless_ack_timeout_s(
            resilience_config=cfg,
            chunk_ack_timeout_s=chunk_ack_timeout_s,
            has_first_chunk=False,
        )
        assert virtual_clock_s < effective_timeout

    post_first_chunk_timeout = ingress.effective_lossless_ack_timeout_s(
        resilience_config=cfg,
        chunk_ack_timeout_s=chunk_ack_timeout_s,
        has_first_chunk=True,
    )
    assert post_first_chunk_timeout == chunk_ack_timeout_s


def test_wiring_server_ctx_has_resilience_config() -> None:
    source = SERVER_PY.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(SERVER_PY))
    has_ctx_key = any(
        isinstance(node, ast.Constant) and node.value == "resilience_config"
        for node in ast.walk(tree)
    )
    assert has_ctx_key, "bridges/agy-bridge/server.py ctx must include 'resilience_config'"


def test_wiring_server_health_calls_deadline_ingress() -> None:
    source = SERVER_PY.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(SERVER_PY))
    calls_health_fields = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "health_fields"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "deadline_ingress"
        for node in ast.walk(tree)
    )
    assert calls_health_fields, (
        "bridges/agy-bridge/server.py health endpoint must call "
        "deadline_ingress.health_fields()"
    )


def test_wiring_midstream_first_event_limit_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_STREAM_FIRST_EVENT_TIMEOUT_S", "840")
    midstream = _import_midstream_resilience()

    limit = midstream._first_event_limit({})
    assert limit == 840.0


def test_wiring_midstream_no_hardcoded_120_literal() -> None:
    path = _find_midstream_resilience_path()
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    has_120_float = any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, float)
        and node.value == 120.0
        for node in ast.walk(tree)
    )
    assert not has_120_float, f"{path} must not contain hardcoded literal 120.0"


def test_resolve_resilience_config_clamps_by_safety_cap():
    di = _import_module("agy_runtime.deadline_ingress")
    cfg = di.resolve_resilience_config(
        env={
            "BRIDGE_STREAM_FIRST_EVENT_TIMEOUT_S": "600",
            "BRIDGE_STREAM_IDLE_TIMEOUT_S": "100",
            "BRIDGE_STREAM_SAFETY_CAP_S": "30",
        }
    )
    assert (
        cfg.first_event_timeout_s,
        cfg.idle_timeout_s,
        cfg.safety_cap_s,
        cfg.pre_output_budget_s,
    ) == (30.0, 30.0, 30.0, 30.0)
    cfg = di.resolve_resilience_config(
        headers={
            "x-first-event-timeout-seconds": "600",
            "x-timeout-seconds": "100",
            "x-watchdog-cap-seconds": "30",
        }
    )
    assert (
        cfg.first_event_timeout_s,
        cfg.idle_timeout_s,
        cfg.safety_cap_s,
        cfg.pre_output_budget_s,
    ) == (30.0, 30.0, 30.0, 30.0)


def test_timeout_phase_render_derives_phase_without_explicit_timeout_phase():
    tpr = _import_module("agy_runtime.timeout_phase_render")
    assert tpr.timeout_error_body(
        {
            "state": "idle_timeout",
            "timeout_reason": "idle_timeout",
            "had_progress": True,
        },
        60.0,
    )["timeout_phase"] == "idle_timeout"
    assert tpr.timeout_error_body(
        {"state": "timeout", "timeout_reason": "safety_cap", "had_progress": True},
        60.0,
    )["timeout_phase"] == "safety_cap"
    assert tpr.timeout_error_body(
        {"state": "timeout", "timeout_reason": "idle", "had_progress": False},
        60.0,
    )["timeout_phase"] == "first_event_timeout"
