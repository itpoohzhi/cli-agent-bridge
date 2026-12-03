"""RED-тесты AD-006/VER-006 для ограниченного сбора stderr и классификации диагностики дочернего процесса."""
from __future__ import annotations

import logging
import math
import os
from types import ModuleType

import pytest


def _diag_mod() -> ModuleType:
    from core.stdio_resident import child_diagnostics

    return child_diagnostics


def test_config_reads_validated_values_and_rejects_invalid() -> None:
    mod = _diag_mod()
    cfg = mod.parse_child_diagnostics_config(
        {"CHILD_DIAGNOSTICS_SETTLE_S": "0.35", "CHILD_DIAGNOSTICS_MAX_STDERR_BYTES": "256"},
        {"settle_s": 0.15, "max_stderr_bytes": 96, "max_stderr_lines": 12},
    )
    assert cfg.settle_s == pytest.approx(0.15)
    assert cfg.max_stderr_bytes == 96
    assert cfg.max_stderr_lines == 12

    env_cfg = mod.parse_child_diagnostics_config(
        {"CHILD_DIAGNOSTICS_SETTLE_S": "0.25", "CHILD_DIAGNOSTICS_MAX_STDERR_BYTES": "128"},
        {},
    )
    assert env_cfg.settle_s == pytest.approx(0.25)
    assert env_cfg.max_stderr_bytes == 128

    invalid_cases = (
        {"settle_s": -0.1},
        {"settle_s": math.nan},
        {"settle_s": True},
        {"max_stderr_bytes": 0},
        {"max_stderr_bytes": -16},
        {"max_stderr_lines": 0},
    )
    for bad in invalid_cases:
        with pytest.raises(ValueError):
            mod.parse_child_diagnostics_config({}, bad)


def test_bounded_nonblocking_stderr_capture_with_open_pipe() -> None:
    mod = _diag_mod()
    cfg = mod.parse_child_diagnostics_config({}, {"settle_s": 0.2, "max_stderr_bytes": 32, "max_stderr_lines": 8})
    collector = mod.BoundedStderrCollector(cfg.max_stderr_bytes, max_lines=cfg.max_stderr_lines)
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"first-line\n")
        read_now = collector.drain_nonblocking(r_fd)
        assert read_now == len(b"first-line\n")
        assert "first-line" in collector.snapshot_redacted()
        assert collector.truncated is False

        # Пишущий конец всё ещё открыт: повторное чтение не должно блокироваться.
        assert collector.drain_nonblocking(r_fd) == 0

        os.write(w_fd, b"Z" * 200)
        _ = collector.drain_nonblocking(r_fd)
        redacted = collector.snapshot_redacted()
        assert len(redacted.encode("utf-8")) <= cfg.max_stderr_bytes
        assert collector.truncated is True
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_redacts_secrets_and_prompts_pre_emit_without_raw_tail(caplog: pytest.LogCaptureFixture) -> None:
    mod = _diag_mod()
    cfg = mod.parse_child_diagnostics_config({}, {"settle_s": 0.2, "max_stderr_bytes": 1024, "max_stderr_lines": 32})
    emitted: list[dict[str, object]] = []
    prompt_secret = "confidential-user-prompt-body-42"
    secrets = (
        "sk-ant-api03-TESTSECRET987654",
        "bearer-secret-token-42",
        "sk-proj-openaisecret-777",
        "key-secret-env-123",
        "hunter2pass",
        "qtok555",
        prompt_secret,
    )
    diag = mod.ChildTurnDiagnostics(cfg, prompt_fragments=(prompt_secret,), emit_fn=emitted.append)
    raw_stderr = (
        f"auth=Bearer {secrets[1]} api={secrets[0]} openai={secrets[2]} "
        f"ANTHROPIC_API_KEY={secrets[3]} url=https://svc:{secrets[4]}@proxy.local:8443/v1?token={secrets[5]} "
        f"prompt={prompt_secret}\n"
    ).encode("utf-8")
    diag.stderr_collector.feed(raw_stderr)

    with caplog.at_level(logging.DEBUG, logger="core.stdio_resident"):
        payload = diag.emit_failure(exit_code=1, reason="spawn_error")

    assert len(emitted) == 1
    assert emitted[0] == payload
    for forbidden_key in ("raw_tail", "raw_stderr", "prompt", "stdin_payload"):
        assert forbidden_key not in payload
    rendered = f"{payload!r}\n{diag.stderr_collector.snapshot_redacted(prompt_fragments=(prompt_secret,))}\n{caplog.text}"
    for secret in secrets:
        assert secret not in rendered


def test_stdin_write_error_classification_and_state_flags() -> None:
    mod = _diag_mod()
    cfg = mod.parse_child_diagnostics_config({}, {"settle_s": 0.2, "max_stderr_bytes": 256, "max_stderr_lines": 16})
    diag = mod.ChildTurnDiagnostics(cfg)
    diag.mark_stdin_write_error(BrokenPipeError("broken pipe"))
    payload = diag.emit_failure(exit_code=None)

    assert diag.accepted_input is False
    assert diag.output_seen is False
    assert diag.stdin_write_error == "BrokenPipeError"
    assert payload["accepted_input"] is False
    assert payload["output_seen"] is False
    assert payload["stdin_write_error"] == "BrokenPipeError"
    assert payload["event"] == "stdin_write_error"
    assert payload["event"] != "child_exited_before_input"


def test_child_exited_before_input_emitted_only_when_exit_proven() -> None:
    mod = _diag_mod()
    cfg = mod.parse_child_diagnostics_config({}, {"settle_s": 0.2, "max_stderr_bytes": 256, "max_stderr_lines": 16})

    before_input = mod.ChildTurnDiagnostics(cfg)
    before_input.mark_stdin_write_error(BrokenPipeError("epipe"))
    ev_before = before_input.emit_failure(exit_code=1)
    assert ev_before["event"] == "child_exited_before_input"
    assert ev_before["accepted_input"] is False

    after_input_no_output = mod.ChildTurnDiagnostics(cfg)
    after_input_no_output.mark_input_accepted()
    ev_after_input = after_input_no_output.emit_failure(exit_code=1)
    assert after_input_no_output.accepted_input is True
    assert after_input_no_output.output_seen is False
    assert ev_after_input["event"] != "child_exited_before_input"

    after_output = mod.ChildTurnDiagnostics(cfg)
    after_output.mark_input_accepted()
    after_output.mark_output_seen()
    ev_after_output = after_output.emit_failure(exit_code=1)
    assert after_output.accepted_input is True
    assert after_output.output_seen is True
    assert ev_after_output["event"] != "child_exited_before_input"
