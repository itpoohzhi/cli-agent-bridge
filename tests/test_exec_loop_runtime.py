"""Файловая изоляция, группы процессов и фрагментированный SSE без сети."""
from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

import json
import os
import shlex
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from core.exec_loop_runner import ExecLoopRunner
from core.exec_loop_tools_exec import ExecLoopToolRuntime
from core.exec_loop_types import LoopSinkProtocol, ToolCallRequest, ToolExecutionResult
from tests.test_exec_loop_contract import Sink, context, tool


def call(name: str, **arguments: object) -> ToolCallRequest:
    """Создать вызов с валидными JSON-аргументами."""
    return ToolCallRequest("runtime-call", name, json.dumps(arguments))


@pytest.mark.parametrize("profile,unrestricted", [("ro", False), ("coder", False), ("coder", True)])
def test_profile_tools(tmp_path: Path, profile: str, unrestricted: bool) -> None:
    """Профили контролируют чтение, изменение файлов и запуск команд."""
    _ = (tmp_path / "a").write_text("old")
    ctx = replace(context(tmp_path), profile=profile, unrestricted_coder=unrestricted)
    runtime = ExecLoopToolRuntime()
    try:
        for name in ("read_file", "list_directory"):
            path = "a" if name == "read_file" else "."
            assert runtime.execute(call(name, path=path), ctx).ok
        for request in (call("write_file", path="a", content="old"),
                        call("apply_patch", path="a", target="old", replacement="new"),
                        call("bash", command="pwd")):
            result = runtime.execute(request, ctx)
            allowed = profile == "coder" and (request.name != "bash" or unrestricted)
            assert result.ok is allowed
            if not allowed:
                assert result.error_code == "exec_loop_tool_forbidden"
            elif request.name == "bash":
                assert Path(result.output.strip()).resolve() == tmp_path.resolve()
        assert (tmp_path / "a").read_text() == ("old" if profile == "ro" else "new")
    finally:
        runtime.close()


@pytest.mark.parametrize("name", ["read_file", "write_file", "apply_patch", "list_directory"])
@pytest.mark.parametrize("kind", ["traversal", "absolute", "symlink", "sensitive"])
def test_path_confinement(tmp_path: Path, name: str, kind: str) -> None:
    """Каждый файловый инструмент отклоняет все формы выхода за границы."""
    cwd, outside = tmp_path / "cwd", tmp_path / "outside"
    cwd.mkdir()
    outside.mkdir()
    _ = (outside / "data").write_text("secret")
    (cwd / "link").symlink_to(outside, target_is_directory=True)
    (cwd / "sensitive").mkdir()
    _ = (cwd / "sensitive" / "data").write_text("secret")
    paths = {"traversal": "../outside", "absolute": str(outside),
             "symlink": "link", "sensitive": "sensitive"}
    path = paths[kind] + ("" if name == "list_directory" else "/data")
    arguments: dict[str, object] = {"path": path}
    if name == "write_file":
        arguments["content"] = "changed"
    if name == "apply_patch":
        arguments.update(target="secret", replacement="changed")
    ctx = replace(context(cwd), sensitive_roots=(str(cwd / "sensitive"),))
    runtime = ExecLoopToolRuntime()
    try:
        result = runtime.execute(call(name, **arguments), ctx)
        assert not result.ok
        assert result.output == ("sensitive_path" if kind == "sensitive" else "path_outside_cwd")
        assert (outside / "data").read_text() == "secret"
        assert (cwd / "sensitive" / "data").read_text() == "secret"
    finally:
        runtime.close()


def test_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Дочерний env не содержит имён или значений родительских секретов."""
    keys = ("BRIDGE_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CUSTOM_SECRET_TOKEN")
    for key in keys:
        monkeypatch.setenv(key, "sentinel-" + key)
    runtime = ExecLoopToolRuntime()
    try:
        result = runtime.execute(call("bash", command="env"),
                                 replace(context(tmp_path), unrestricted_coder=True))
        assert result.ok
        assert "PATH=" in result.output
        assert all(key not in result.output and "sentinel-" + key not in result.output for key in keys)
    finally:
        runtime.close()


def test_bounded_drain(tmp_path: Path) -> None:
    """Вывод больше ёмкости pipe осушается полностью с ограничением памяти результата."""
    ctx = replace(context(tmp_path), unrestricted_coder=True)
    command = shlex.quote(sys.executable) + ' -c "import sys; sys.stdout.write(\'x\' * 262144)"'
    runtime = ExecLoopToolRuntime()
    try:
        result = runtime.execute(call("bash", command=command), ctx)
        assert result.ok and result.exit_code == 0 and result.truncated
        assert len(result.output.encode("utf-8")) <= ctx.limits.tool_output_max_bytes
    finally:
        runtime.close()


def wait_for_pid(path: Path, finished: threading.Event) -> int:
    """Ожидать публикации PID без зависимости от скорости запуска shell."""
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text().strip())
        assert not finished.wait(0.01), "процесс завершился до публикации PID"
    pytest.fail("дочерний процесс не опубликовал PID")


def assert_pid_gone(pid: int) -> None:
    """Дать ОС короткий срок на уборку потомка, затем проверить ESRCH."""
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.parametrize("mode", ["timeout", "close", "cancel"])
def test_process_group_cleanup(tmp_path: Path, mode: str) -> None:
    """Таймаут, close и cancel_check убирают shell вместе с фоновым потомком."""
    cancel, finished = threading.Event(), threading.Event()
    runtime = ExecLoopToolRuntime(cancel_check=cancel.is_set)
    limits = replace(context(tmp_path).limits, tool_timeout_s=0.4 if mode == "timeout" else 2.0)
    ctx = replace(context(tmp_path), unrestricted_coder=True, limits=limits)
    pid_path = tmp_path / "child.pid"
    command = "sleep 30 & echo $! | tee child.pid; wait"
    results: list[ToolExecutionResult] = []
    def execute() -> None:
        """Сохранить результат фонового выполнения и сигнал завершения."""
        try:
            results.append(runtime.execute(call("bash", command=command), ctx))
        finally:
            finished.set()
    worker = threading.Thread(target=execute, daemon=True)
    worker.start()
    try:
        pid = wait_for_pid(pid_path, finished)
        if mode == "close":
            runtime.close()
        if mode == "cancel":
            cancel.set()
        assert finished.wait(2.0), "группа процессов не остановлена"
        worker.join()
        assert len(results) == 1 and not results[0].ok
        assert_pid_gone(pid)
        if mode != "timeout":
            assert results[0].error_code == "exec_loop_cancelled"
    finally:
        runtime.close()
        worker.join(2.0)


def test_process_group_cleanup_killpg_permission_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Регрессия f006: EPERM от os.killpg в уборке группы не поднимает ошибку."""
    calls = {"count": 0}

    def fake_killpg(pgid: int, sig: int) -> None:
        calls["count"] += 1
        raise PermissionError("os.killpg: Operation not permitted")

    monkeypatch.setattr("core.exec_loop_tools_exec.os.killpg", fake_killpg)
    runtime = ExecLoopToolRuntime()
    raised = None
    try:
        result = runtime.execute(call("bash", command="echo ok"),
                                replace(context(tmp_path), unrestricted_coder=True))
        assert result.ok and result.exit_code == 0 and result.output.strip() == "ok"
    except BaseException as exc:  # noqa: BLE001 - регрессия не должна поднять исключение
        raised = exc
    finally:
        runtime.close()
    assert raised is None, raised
    assert calls["count"] >= 1


class FragmentedUpstream:
    """Транспорт с разрывами JSON, UTF-8 и повторяющейся статистикой."""

    def __init__(self) -> None:
        self.requests: list[Mapping[str, Any]] = []

    def __call__(self, request: Mapping[str, object], raw_body: bytes,
                 headers: Mapping[str, str], sink: LoopSinkProtocol) -> None:
        assert json.loads(raw_body) == request and headers["Content-Type"] == "application/json"
        self.requests.append(request)
        sink.start(200, [("Content-Type", "text/event-stream")])
        if len(self.requests) == 1:
            deltas = [{"tool_calls": [{"index": 0, "id": "frag-1", "type": "function",
                       "function": {"name": "write_file", "arguments": '{"path":"'}}]},
                      {"tool_calls": [{"index": 0, "function": {
                          "arguments": 'a","content":"ёж"}'}}]}]
        else:
            deltas = [{"content": "готово"}]
        frames = [{"choices": [{"delta": delta}]} for delta in deltas]
        frames += [{"usage": {"prompt_tokens": value, "completion_tokens": 2,
                               "total_tokens": value + 2}} for value in (1, 3, 3)]
        raw = b"".join(b"data: " + json.dumps(frame, ensure_ascii=False).encode() + b"\n\n"
                       for frame in frames) + b"data: [DONE]\n\n"
        for offset in range(len(raw)):
            sink.write(raw[offset:offset + 1])


def test_fragmented_sse_usage(tmp_path: Path) -> None:
    """Фрагменты восстанавливают точный вызов, usage берётся последним за ход."""
    upstream, sink = FragmentedUpstream(), Sink()
    runtime = Mock(wraps=ExecLoopToolRuntime())
    result = ExecLoopRunner(upstream, runtime).run(context(tmp_path, True), {}, {}, sink)
    assert result.ok and len(upstream.requests) == 2
    runtime.execute.assert_called_once_with(ToolCallRequest(
        "frag-1", "write_file", '{"path":"a","content":"ёж"}'), context(tmp_path, True))
    assert (tmp_path / "a").read_text() == "ёж"
    assert dict(result.usage) == {"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10}
    assert sink.frames()[-1]["usage"] == dict(result.usage)
    assert sink.frames()[-1]["choices"][0]["delta"]["content"] == "готово"
    runtime.close.assert_called_once()


@pytest.mark.parametrize("revoke", [False, True])
def test_heartbeat_and_kill_switch(tmp_path: Path, revoke: bool) -> None:
    """Медленный инструмент даёт heartbeat; отзыв между ходами завершает runtime."""
    from tests.test_exec_loop_contract import Upstream

    revoked = threading.Event()
    upstream = Upstream([[tool("bash", {"command": "sleep 0.25"})], []])
    runtime = Mock(wraps=ExecLoopToolRuntime())
    execute = runtime.execute
    def slow_execute(request: ToolCallRequest, ctx: Any) -> ToolExecutionResult:
        """Отозвать разрешение после настоящего медленного инструмента."""
        result = execute(request, ctx)
        if revoke:
            revoked.set()
        return result
    runtime.execute = Mock(side_effect=slow_execute)
    sink = Sink()
    ctx = replace(context(tmp_path, True), unrestricted_coder=True,
                  limits=replace(context(tmp_path).limits, keepalive_interval_s=0.05))
    result = ExecLoopRunner(upstream, runtime, kill_switch_check=revoked.is_set).run(ctx, {}, {}, sink)
    assert b"[server-loop: keepalive]" in b"".join(sink.chunks)
    reasoning = [f["choices"][0]["delta"].get("reasoning_content", "")
                 for f in sink.frames() if "choices" in f]
    assert any("[server-loop: keepalive]" in text for text in reasoning)
    assert result.ok is not revoke
    assert result.error_code == ("exec_loop_cancelled" if revoke else None)
    assert len(upstream.requests) == (1 if revoke else 2)
    runtime.close.assert_called_once()
