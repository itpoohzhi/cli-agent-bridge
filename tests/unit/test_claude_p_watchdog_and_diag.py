"""Exercise bridge methods without importing or starting the HTTP service."""
from __future__ import annotations

import ast
import os
import re
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.cli_upstream_diag import (
    UpstreamOutcome,
    classify_cli_upstream,
    diag_config_from_env,
    extract_stdout_error_text,
    is_watchdog_stop_reason,
)

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = ROOT / "bridges" / "claude-p-bridge"


def bridge_method(name, namespace):
    tree = ast.parse((BRIDGE / "server.py").read_text(encoding="utf-8"))
    node = next(
        item for item in ast.walk(tree)
        if isinstance(item, ast.FunctionDef) and item.name == name
    )
    node.decorator_list = []
    future = ast.parse("from __future__ import annotations").body[0]
    module = ast.Module(body=[future, node], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(BRIDGE / "server.py"), "exec"), namespace)
    return namespace[name]


def test_rate_limit_default_and_headers():
    rate = runpy.run_path(str(BRIDGE / "claude_rate_limit.py"))
    out = {"result": {"api_error_status": 429, "result": "quota reached"}}
    error = rate["rate_limit_error_body"](out)
    assert error["code"] == 429
    assert error["retry_after_s"] == 1
    assert rate["error_headers"](error) == {"Retry-After": "1"}
    for code in (429, 503):
        assert rate["error_headers"]({"code": code}) == {"Retry-After": "1"}
    assert rate["error_headers"]({"code": 502}) is None
    assert rate["error_headers"]({"code": 429, "retry_after_s": 2.2}) == {"Retry-After": "3"}


def test_first_token_watchdog_stops_drains_and_returns_504():
    events = []
    controller = SimpleNamespace(
        watchdog_interval_s=0,
        check=lambda pid: (True, "first_token_timeout", None),
        close=lambda: events.append("controller_closed"),
    )
    namespace = {
        "time": SimpleNamespace(monotonic=lambda: 10),
        "is_watchdog_stop_reason": is_watchdog_stop_reason,
        "_kill_group": lambda proc: events.append(("kill", proc.pid)),
        "_watchdog_for": lambda run: controller,
        "_client_gone": lambda connection: False,
        "STDERR_DRAIN_S": 0.1,
    }
    check = bridge_method("check_watchdog", namespace)
    execute = bridge_method("execute", namespace)
    run = SimpleNamespace(
        proc=SimpleNamespace(pid=123),
        _stderr_thread=SimpleNamespace(join=lambda timeout: events.append(("drain", timeout))),
    )
    session = SimpleNamespace(run=run, last_check=0)
    session.check_watchdog = lambda active: check(session, active)
    session.state = lambda state, rc, err: {"state": state, "rc": rc, "err": err}
    out = execute(session, object())
    assert out["state"] == "timeout"
    assert "first_token_timeout" in out["err"]
    assert events == [("kill", 123), "controller_closed", ("drain", 0.1)]
    error_body = bridge_method("_error_body", {"rate_limit_error_body": lambda out: None})
    assert error_body(out)["code"] == 504


def redact_canaries(text):
    return re.sub(
        r"sk-ant-[A-Za-z0-9_-]+|Bearer\s+[A-Za-z0-9._-]+|ya29\.[A-Za-z0-9._-]+",
        "[REDACTED]",
        text,
    )


def test_done_dispatch_drains_delayed_stderr():
    import threading

    release = threading.Event()
    err_box = []

    def stderr_reader():
        assert release.wait(1.0)
        err_box.append("complete stderr message\n")

    thread = threading.Thread(target=stderr_reader)
    runner = SimpleNamespace(
        normalizer=SimpleNamespace(finish=release.set), gone=False,
        run=SimpleNamespace(err_box=err_box, _stderr_thread=thread),
        state=lambda state, rc, err="": {"state": state, "rc": rc, "err": err},
    )
    dispatch = bridge_method("dispatch", {"STDERR_DRAIN_S": 1.0})
    thread.start()
    try:
        out = dispatch(runner, "done", 1)
        assert out["err"] == "complete stderr message\n"
        assert not thread.is_alive()
    finally:
        release.set()
        thread.join(timeout=1.0)


def test_legacy_done_log_does_not_duplicate_stderr_tail(monkeypatch):
    import json

    monkeypatch.setenv("CLAUDE_DIAG_V2", "0")
    logs = []
    namespace = {
        "time": SimpleNamespace(monotonic=lambda: 10), "os": os, "json": json,
        "format_claude_done_fields": lambda *args: "done stderr_tail=existing",
        "format_done_usage_suffix": lambda *args: "",
        "load_admission_idle_config": lambda: None,
        "UpstreamOutcome": UpstreamOutcome,
        "classify_cli_upstream": classify_cli_upstream,
        "extract_stdout_error_text": extract_stdout_error_text,
        "diag_config_from_env": diag_config_from_env,
        "redact_log_text": redact_canaries, "_log": logs.append,
        "emit_claude_p_turn": lambda *args: None,
    }
    log_done = bridge_method("_log_turn_done", namespace)
    log_done(
        SimpleNamespace(model="test", effort="low", tag="test"),
        {"state": "done", "rc": 1, "err": "API Error: upstream failed"}, 1,
    )
    assert logs == ["done stderr_tail=existing"]


@pytest.mark.parametrize("v2", ["0", "1"])
def test_stdout_error_is_logged_sanitized(monkeypatch, v2):
    import json

    monkeypatch.setenv("CLAUDE_DIAG_V2", v2)
    monkeypatch.setenv("CLAUDE_DIAG_MAX_TAIL_BYTES", "4096")
    logs = []
    emitted = []
    namespace = {
        "time": SimpleNamespace(monotonic=lambda: 10),
        "os": os,
        "json": json,
        "format_claude_done_fields": lambda *args: "done",
        "format_done_usage_suffix": lambda *args: "",
        "load_admission_idle_config": lambda: None,
        "UpstreamOutcome": UpstreamOutcome,
        "classify_cli_upstream": classify_cli_upstream,
        "extract_stdout_error_text": extract_stdout_error_text,
        "diag_config_from_env": diag_config_from_env,
        "redact_log_text": redact_canaries,
        "_log": logs.append,
        "emit_claude_p_turn": lambda *args: emitted.append(args),
    }
    log_done = bridge_method("_log_turn_done", namespace)
    turn = SimpleNamespace(model="test", effort="low", tag="test")
    secrets = ("sk-ant-seeded-secret", "Bearer seeded-token", "ya29.seeded-token")
    out = {
        "state": "done", "rc": 1, "err": "",
        "result": {"is_error": True, "result": "API Error: " + " ".join(secrets)},
    }
    log_done(turn, out, 1)
    assert len(logs) == 1
    assert "API Error:" in logs[0]
    assert logs[0].count("[REDACTED]") == 3
    assert all(secret not in logs[0] for secret in secrets)
    assert ("category=UPSTREAM_ERROR" in logs[0]) == (v2 == "1")
    assert ("http_status=502" in logs[0]) == (v2 == "1")
    assert emitted == [(turn, out, 9)]
