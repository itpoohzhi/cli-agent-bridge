"""W0/W3 contracts + adversarial QA for direct CLI usage accounting (F-20, parser, runner, lock, symlink, secrets)."""
import ast
import fcntl
import json
import os
import pty
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from core.cli_usage_payload import CLI_USAGE_ALLOWLIST
from core.usage_analytics import aggregate_records

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "cli_usage_run.py"

def _record(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"model": "m", "backend_id": "b", "route": "cli-direct", "transport_kind": "cli",
                           "prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4, "usage_present": True}
    row.update(overrides)
    return row

def _env(target: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    return {**os.environ, "BRIDGE_CLI_USAGE_SINK_ENABLED": "1", "BRIDGE_CLI_USAGE_LOG_PATH": str(target), **(extra or {})}

def _cli_args(target: Path, *command: str) -> list[str]:
    return [sys.executable, str(RUNNER), "--model", "m", "--backend-id", "b", "--route", "cli-direct",
            "--transport-kind", "cli-direct", "--subagent-id", "sid", "--subagent-role", "coder", "--log-path", str(target), "--", *command]

def _run_cli(tmp_path: Path, *command: str, env: dict[str, str] | None = None, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    target = tmp_path / "cli-usage.jsonl"
    return subprocess.run(_cli_args(target, *command), capture_output=True, env=_env(target, env), input=stdin, check=False, timeout=20)

def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

def test_cli_records_without_http_status_are_not_http_errors() -> None:
    """F-20/AD-005: CLI rows without status are unobserved; non-CLI keep legacy error."""
    rows = [_record(request_id="cli", route="cli-direct"), _record(request_id="zero", route="cli-zero-canon", transport_kind="cli-direct"),
            _record(request_id="fallback", route="direct-cli", transport_kind=""), _record(request_id="route-mode", route="", transport_kind="", route_mode="cli-zero-canon"),
            _record(request_id="ok", http_status=200), _record(request_id="bad", http_status=500),
            _record(request_id="opencode", route="opencode-go", transport_kind="http"),
            _record(request_id="legacy", route="direct-http", transport_kind=""), _record(request_id="http-kind", route="cli-direct", transport_kind="http")]
    s = aggregate_records(rows)["summary"]
    assert (s["total_requests"], s["prompt_tokens"], s["ok_requests"], s["error_requests"]) == (9, 27, 1, 4)

def test_http_status_priority_for_cli_records() -> None:
    s = aggregate_records([_record(http_status=201, status_code=500), _record(http_status=503, status_code=201)])["summary"]
    assert s["ok_requests"] == 1 and s["error_requests"] == 1

def test_parse_vendor_fixtures_and_last_event_wins() -> None:
    from core.cli_usage_payload import parse_cli_usage_payload
    cases = [
        ({"usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2, "cachedContentTokenCount": 1, "totalTokenCount": 5}}, 3, 2, 1),
        ({"type": "result", "usage": {"input_tokens": 3, "output_tokens": 2, "cache_read_input_tokens": 1}}, 4, 2, 1),
        ({"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}}, 3, 2, 0),
        ({"type": "step_finish", "part": {"tokens": {"input": 3, "output": 2, "cache": {"read": 1, "write": 0}}}}, 3, 2, 1),
        ({"prompt_tokens": 3, "completion_tokens": 2, "cached_tokens": 1}, 3, 2, 1),
        ({"result": {"usage": {"promptTokenCount": 3, "candidatesTokenCount": 2}}}, 3, 2, 0)]
    for payload, prompt, completion, cached in cases:
        got = parse_cli_usage_payload(json.dumps(payload))
        assert got is not None
        assert (got["prompt_tokens"], got["completion_tokens"], got["cached_tokens"]) == (prompt, completion, cached)
    assert parse_cli_usage_payload('{"usage":{"prompt_tokens":1}}\n{"usage":{"prompt_tokens":9}}\n')["prompt_tokens"] == 9

def test_runner_preserves_stdout_and_exit_code(tmp_path: Path) -> None:
    code = ("import sys; sys.stdout.buffer.write(b'head\\n'); "
            "sys.stdout.buffer.write(b'{\\\"usage\\\":{\\\"prompt_tokens\\\":3,\\\"completion_tokens\\\":2}}\\n'); sys.stdout.buffer.write(b'tail\\n'); sys.stdout.flush(); sys.exit(7)")
    result = _run_cli(tmp_path, sys.executable, "-c", code)
    assert result.returncode == 7
    assert result.stdout == b'head\n{"usage":{"prompt_tokens":3,"completion_tokens":2}}\ntail\n'
    rows = _records(tmp_path / "cli-usage.jsonl")
    assert len(rows) == 1 and rows[0]["total_tokens"] == 5 and "http_status" not in rows[0]
    assert aggregate_records(rows)["summary"]["ok_requests"] == 0  # rc!=0 не фабрикует HTTP-статус
    assert aggregate_records(rows)["summary"]["error_requests"] == 0
    off = _run_cli(tmp_path / "disabled", sys.executable, "-c", "print('ok')", env={"BRIDGE_CLI_USAGE_SINK_ENABLED": "0"})
    assert off.returncode == 0 and off.stdout == b"ok\n" and not (tmp_path / "disabled" / "cli-usage.jsonl").exists()
    evicted = _run_cli(tmp_path / "evicted", sys.executable, "-c",
                       "print('{\\\"usage\\\":{\\\"prompt_tokens\\\":3}}'); print('x' * 100)", env={"BRIDGE_CLI_USAGE_TAIL_BYTES": "32"})
    assert evicted.returncode == 0 and _records(tmp_path / "evicted" / "cli-usage.jsonl")[0]["usage_present"] is False
    missing = _run_cli(tmp_path / "spawn", str(tmp_path / "does-not-exist"))
    assert missing.returncode == 127
    assert _records(tmp_path / "spawn" / "cli-usage.jsonl")[0]["usage_missing_reason"] == "spawn_error"

def test_runner_primitives_write_all_tail_waitid(monkeypatch: pytest.MonkeyPatch) -> None:
    from core import cli_usage_runner as runner
    calls: list[int] = []
    def fake_write(_fd: int, view: memoryview) -> int:
        calls.append(len(view))
        if len(calls) == 1:
            raise InterruptedError("eintr")
        return 0 if len(calls) >= 4 else min(2, len(view))
    monkeypatch.setattr(runner.os, "write", fake_write)
    with pytest.raises(OSError):
        runner._write_all(1, b"abcdef")
    assert calls == [6, 6, 4, 2]  # EINTR повтор, short write дозаписан, zero write -> OSError
    tail = runner.StdoutTail(6)
    tail.feed(b"ab\n")
    tail.feed(b"cd\nef")
    assert tail.decode_tail() == "cd\nef"  # вытесненная неполная строка отброшена до первого \n
    exact = runner.StdoutTail(4)
    exact.feed(b"abcd")
    assert exact.decode_tail() == "abcd"
    big = runner.StdoutTail(4)
    big.feed(b"0123456789")
    assert big.decode_tail() == ""  # oversized chunk: последние cap bytes, без \n -> пусто
    assert runner._HAS_WAITID == (hasattr(os, "waitid") and hasattr(os, "WNOWAIT"))
    monkeypatch.setattr(runner, "_HAS_WAITID", False)
    assert runner._leader_exited(os.getpid()) is False

def test_stderr_inherited_and_stdout_realtime(tmp_path: Path) -> None:
    gate = tmp_path / "gate"
    code = ("import os, sys, time; sys.stderr.write('err-line\\n'); sys.stderr.flush(); sys.stdout.write('first\\n'); sys.stdout.flush(); deadline = time.monotonic() + 10\n"
            "while not os.path.exists(sys.argv[1]) and time.monotonic() < deadline: time.sleep(0.01)\n"
            "sys.stdout.write('second\\n'); sys.stdout.flush()")
    target = tmp_path / "cli-usage.jsonl"
    proc = subprocess.Popen(_cli_args(target, sys.executable, "-c", code, str(gate)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(target))
    try:
        assert proc.stdout.readline() == b"first\n"  # строка пришла ДО завершения ребёнка: realtime
        gate.touch()
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0 and out == b"second\n" and err == b"err-line\n"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signal_forwarded_group_cleaned_and_emitted(tmp_path: Path, sig: int) -> None:
    pids = tmp_path / "pids"
    code = ("import os, signal, subprocess, sys, time; signal.signal(int(sys.argv[2]), signal.SIG_DFL); "
            "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); open(sys.argv[1], 'w').write(f'{os.getpid()} {os.getpgrp()} {g.pid}'); "
            "print('{\"usage\":{\"prompt_tokens\":3}}', flush=True); time.sleep(30)")
    target = tmp_path / "cli-usage.jsonl"
    proc = subprocess.Popen(_cli_args(target, sys.executable, "-c", code, str(pids), str(sig)), stdout=subprocess.PIPE, env=_env(target))
    try:
        assert proc.stdout.readline() == b'{"usage":{"prompt_tokens":3}}\n'
        leader, pgid, grand = (int(v) for v in pids.read_text().split())
        assert pgid == leader != os.getpgrp()  # owned group, не группа pytest; leader unreaped до cleanup
        proc.send_signal(sig)
        proc.communicate(timeout=15)
        assert proc.returncode == -sig  # signal death воспроизведён после эмиссии/reap
        rec, = _records(target)
        assert rec["prompt_tokens"] == 3
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(grand, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            pytest.fail(f"grandchild {grand} survived group cleanup")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

def test_real_lock_contention_fail_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.cli_usage_sink import CliUsageSink
    target = tmp_path / "cli-usage.jsonl"
    lock = tmp_path / "cli-usage.jsonl.lock"
    lock.touch()
    fd = os.open(lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        monkeypatch.setenv("BRIDGE_CLI_USAGE_SINK_ENABLED", "1")
        monkeypatch.setenv("BRIDGE_CLI_USAGE_LOCK_BUDGET_S", "0.02")
        started = time.monotonic()
        assert CliUsageSink(str(target)).write(_record()) is False
        assert time.monotonic() - started < 0.5
        res = _run_cli(tmp_path, sys.executable, "-c", "import sys; sys.exit(5)", env={"BRIDGE_CLI_USAGE_LOCK_BUDGET_S": "0.02"})
        assert res.returncode == 5 and _records(target) == []
    finally:
        os.close(fd)  # закрытие fd освобождает flock; lock-файл не удаляется

def test_symlink_target_e2e_and_unsafe_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.cli_usage_sink import CliSinkConfig, CliUsageSink
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (tmp_path / "cli-usage.jsonl").symlink_to(victim)
    res = _run_cli(tmp_path, sys.executable, "-c", "print('ok')")
    assert res.returncode == 0 and res.stdout == b"ok\n" and victim.read_text() == "keep"
    monkeypatch.setenv("BRIDGE_CLI_USAGE_SINK_ENABLED", "1")
    rot = tmp_path / "rot" / "cli-usage.jsonl"
    sink = CliUsageSink(str(rot), CliSinkConfig(max_bytes=10, max_archives=3))
    assert sink.write(_record()) is True
    (rot.parent / "cli-usage.jsonl.1").symlink_to(victim)  # race: архив подменён симлинком
    assert sink.write(_record()) is False and victim.read_text() == "keep"

def test_secrets_and_raw_output_never_persisted(tmp_path: Path) -> None:
    secret, out_dir = "sk-SUPERSECRET123456", tmp_path / "out"
    code = ("import sys; print('PROMPT: tell me a secret'); "
            f"print('Authorization: Bearer {secret}'); print('{{\"usage\":{{\"prompt_tokens\":3,\"completion_tokens\":2}}}}'); sys.stdout.flush()")
    res = _run_cli(out_dir, sys.executable, "-c", code)
    assert res.returncode == 0
    raw = (out_dir / "cli-usage.jsonl").read_text(encoding="utf-8")
    for leaked in ("PROMPT", "Authorization", secret, "Bearer"):
        assert leaked not in raw
    rec = json.loads(raw)
    assert set(rec) <= set(CLI_USAGE_ALLOWLIST) and rec["prompt_tokens"] == 3
    assert {p.name for p in out_dir.iterdir()} <= {"cli-usage.jsonl", "cli-usage.jsonl.lock"}

def test_stdin_non_tty_inherited_tty_devnull(tmp_path: Path) -> None:
    code = "import sys; sys.stdout.write('got:' + sys.stdin.read())"
    res = _run_cli(tmp_path, sys.executable, "-c", code, stdin=b"ping\n")
    assert res.returncode == 0 and res.stdout == b"got:ping\n"
    target = tmp_path / "tty" / "cli-usage.jsonl"
    master, slave = pty.openpty()
    proc = None
    try:
        proc = subprocess.Popen(_cli_args(target, sys.executable, "-c", code), stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(target))
        out, _ = proc.communicate(timeout=15)
        assert proc.returncode == 0 and out == b"got:"  # TTY stdin -> DEVNULL, без SIGTTIN-зависания
    finally:
        os.close(slave)
        os.close(master)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()

def test_l3_fake_cli_canonical_record_backend_inference_help(tmp_path: Path) -> None:
    payload = '{"type":"result","usage":{"input_tokens":3,"output_tokens":2,"cache_read_input_tokens":1}}'
    script = tmp_path / "fakecli.sh"
    script.write_text(f"#!/bin/sh\nprintf '%s\\n' '{payload}'\n")
    script.chmod(0o755)
    target = tmp_path / "cli-usage.jsonl"
    args = [sys.executable, str(RUNNER), "--model", "test-model", "--log-path", str(target), "--", str(script)]
    res = subprocess.run(args, capture_output=True, env=_env(target), check=False, timeout=20)
    assert res.returncode == 0 and res.stdout == (payload + "\n").encode()
    rec, = _records(target)
    assert rec["prompt_tokens"] == 4 and rec["cached_tokens"] == 1 and rec["backend_id"] == "fakecli"
    assert "http_status" not in rec and rec["route"] == rec["transport_kind"] == "cli-direct"
    assert rec["usage_present"] is True and rec["elapsed_ms"] >= 0 and rec["model"] == "test-model"
    help_res = subprocess.run([sys.executable, str(RUNNER), "--help"], capture_output=True, text=True, timeout=20)
    assert help_res.returncode == 0 and "SIGKILL" in help_res.stdout and "--" in help_res.stdout

def test_sink_lock_budget_and_test_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core import cli_usage_sink as sink_module
    target = tmp_path / "usage.jsonl"
    monkeypatch.setenv("BRIDGE_CLI_USAGE_SINK_ENABLED", "1")
    calls: list[int] = []
    def blocked(_fd: int, operation: int) -> None:
        calls.append(operation)
        raise BlockingIOError("busy")
    monkeypatch.setattr(sink_module.fcntl, "flock", blocked)
    started = time.monotonic()
    assert sink_module.CliUsageSink(str(target)).write(_record()) is False
    assert time.monotonic() - started < 0.2
    assert calls and calls[0] & sink_module.fcntl.LOCK_NB
    with pytest.raises((ValueError, RuntimeError)):
        sink_module.CliUsageSink()
    with pytest.raises((ValueError, RuntimeError)):
        sink_module.CliUsageSink(os.path.expanduser("~/.dsh/telemetry/cli-usage.jsonl"))

def test_temp_home_guard_in_clean_process(tmp_path: Path) -> None:
    safe = tmp_path / "safe.jsonl"
    code = (f"from core.cli_usage_sink import CliUsageSink\ntry:\n    CliUsageSink()\nexcept ValueError:\n    pass\nelse:\n    raise SystemExit('temp-HOME guard missed')\nassert CliUsageSink(r'{safe}').write({{'model': 'm'}}) is True\n")
    env = {**os.environ, "HOME": str(tmp_path), "BRIDGE_CLI_USAGE_SINK_ENABLED": "1"}
    env.pop("PYTEST_CURRENT_TEST", None)
    res = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT, capture_output=True, timeout=20)
    assert res.returncode == 0, res.stderr

def _complexity(node: ast.AST) -> int:
    score = 1
    for child in ast.walk(node):
        if child is node or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)):
            score += 1
        elif isinstance(child, ast.comprehension):
            score += len(child.ifs)
    return score

def test_modularity_and_boundary_contract() -> None:
    paths = [ROOT / "tests" / "test_cli_usage_runner.py", ROOT / "core" / "cli_usage_payload.py", ROOT / "core" / "usage_analytics.py",
             ROOT / "core" / "cli_usage_runner.py", ROOT / "core" / "cli_usage_sink.py", ROOT / "scripts" / "cli_usage_run.py"]
    banned = {"cli_usage_payload.py": ("os", "pathlib", "subprocess", "socket", "urllib", "io"),
              "cli_usage_runner.py": ("core.usage_analytics", "server", "adapters", "bridges"),
              "cli_usage_sink.py": ("core.cli_usage_runner", "core.usage_analytics", "server"),
              "cli_usage_run.py": ("server", "adapters", "bridges", "core.usage_analytics", "core.cli_usage_sink")}
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert len(text.splitlines()) <= 300, path
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
                assert len(args) + int(node.args.vararg is not None) + int(node.args.kwarg is not None) <= 5
                assert node.end_lineno - node.lineno + 1 <= 50
                assert _complexity(node) <= 10
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert not any(name == b or name.startswith(b + ".") for b in banned.get(path.name, ())), (path, name)