"""Контракты универсального серверного цикла без сетевого транспорта."""
from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

import ast
import json
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from core import exec_loop_facade, exec_profile_dispatch, passthrough_facade
from core.exec_profile_dispatch import authorize_route_execution
from core.exec_loop_runner import ExecLoopRunner
from core.exec_loop_tools_exec import ExecLoopToolRuntime
from core.exec_loop_types import ExecLoopContext, ExecLoopLimits, LoopSinkProtocol
from core.exec_profile_capabilities import resolve_route_capabilities
from core.exec_profile_codex_wire import thread_policy_params, turn_policy_params
from core.exec_profile_http import build_exec_request
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_types import ALLOWED_EXEC_PROFILES, ExecPlan, ExecPolicyInput
from scripts.check_exec_profile_modularity import function_checks, imports

MODELS = ("gemini-4-hydrogen-xhigh", "gemini-4-neon-high", "step-5",
          "minimax-m4", "gigachat-4-708b-a41")


class Sink:
    """Приёмник внешнего wire с сохранением границ записи."""

    def __init__(self) -> None:
        self.status: int = 0
        self.headers: dict[str, str] = {}
        self.chunks: list[bytes] = []

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status, self.headers = status, dict(headers)

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    def client_gone(self) -> bool:
        return False

    def frames(self) -> list[Any]:
        raw = b"".join(self.chunks)
        if self.headers["Content-Type"] == "application/json":
            return [json.loads(raw)]
        return [json.loads(line[6:]) for line in raw.splitlines()
                if line.startswith(b"data: ") and line != b"data: [DONE]"]


def context(root: Path, stream: bool = False) -> ExecLoopContext:
    """Создать минимальную политику с настоящей временной рабочей папкой."""
    return ExecLoopContext("coder", str(root.resolve()), (), False, ExecLoopLimits(),
                           MODELS[0], stream, "test-loop")


def tool(name: str, arguments: dict[str, object], call_id: str = "call") -> dict[str, Any]:
    """Сформировать исходный вызов в формате OpenAI."""
    return {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments)}}


class Upstream:
    """Последовательный транспорт с проверкой каждого внутреннего запроса."""

    def __init__(self, turns: list[list[dict[str, Any]]]) -> None:
        self.turns: Iterator[list[dict[str, Any]]] = iter(turns)
        self.requests: list[Mapping[str, Any]] = []

    def __call__(self, request: Mapping[str, object], raw_body: bytes,
                 headers: Mapping[str, str], sink: LoopSinkProtocol) -> None:
        assert json.loads(raw_body) == request
        assert not {"extra_body", "cwd", "autonomy", "X-Exec-Profile",
                    "Authorization", "Cookie"}.intersection(request)
        assert not {"x-exec-profile", "authorization", "cookie", "cwd", "autonomy",
                    "extra_body"}.intersection(key.lower() for key in headers)
        assert request["parallel_tool_calls"] is False
        self.requests.append(request)
        for message in self.requests[-1]["messages"]:
            assert message["role"] in {"system", "developer", "user", "assistant", "tool"}
            assert set(message) <= {"role", "content", "name", "tool_call_id", "tool_calls"}
        for schema in self.requests[-1]["tools"]:
            assert set(schema) == {"type", "function"} and schema["type"] == "function"
        calls = next(self.turns)
        sink.start(200, [("Content-Type", "application/json")])
        sink.write(json.dumps({"choices": [{"message": {"content": "" if calls else "готово",
                   "tool_calls": calls}, "finish_reason": "tool_calls" if calls else "stop"}],
                   "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}).encode())


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("protocol", ["http_upstream", "gigachat_gopro_openai"])
def test_capabilities(model: str, protocol: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Все не-native модели получают одинаковый контракт обоих транспортов."""
    adapter = SimpleNamespace(kind=protocol)
    host = SimpleNamespace(PassthroughAdapter=SimpleNamespace)
    route = SimpleNamespace(host=host, model_id=model, model={"backend": model})
    monkeypatch.setattr(exec_profile_dispatch, "is_server_loop_enabled", Mock(return_value=True))
    routed = exec_profile_dispatch._route_capabilities(route, adapter)
    disabled = resolve_route_capabilities("http_upstream", protocol, server_loop_enabled=False)
    enabled = resolve_route_capabilities("http_upstream", protocol, server_loop_enabled=True)
    assert disabled is not None and disabled.supports_server_native is False
    assert enabled is not None and enabled.supports_server_native is True
    assert routed == enabled
    assert enabled.translator_id == "exec-server-loop"
    assert enabled.supported_profiles == ALLOWED_EXEC_PROFILES


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("stream", [True, False])
def test_roundtrip(tmp_path: Path, model: str, stream: bool) -> None:
    """Запись, патч и чтение завершаются финальным ответом и общей статистикой."""
    upstream = Upstream([[tool("write_file", {"path": "a", "content": "old"}, "w")],
                         [tool("apply_patch", {"path": "a", "target": "old", "replacement": "new"}, "p")],
                         [tool("read_file", {"path": "a"}, "r")], []])
    sink = Sink()
    request = {"messages": [{"role": "user", "content": "go"}, {"role": "invalid"}],
               "extra_body": {"cwd": "secret"}, "cwd": "secret", "autonomy": "high",
               "X-Exec-Profile": "coder", "Authorization": "secret", "Cookie": "secret"}
    outcome = ExecLoopRunner(upstream, ExecLoopToolRuntime()).run(
        replace(context(tmp_path, stream), model_id=model), request,
        {"X-Exec-Profile": "coder", "Authorization": "secret", "Cookie": "secret"}, sink)
    assert outcome.ok and outcome.turns_executed == 4 and outcome.tool_calls_executed == 3
    assert (tmp_path / "a").read_text() == "new"
    results = [m for m in upstream.requests[-1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == ["w", "p", "r"]
    assert all(json.loads(m["content"])["ok"] for m in results)
    assert json.loads(results[-1]["content"])["output"] == "new"
    assert sink.status == 200
    assert sink.headers["Content-Type"] == ("text/event-stream" if stream else "application/json")
    frames = sink.frames()
    assert not {"turns_executed", "tool_calls_executed"}.intersection(frames[-1])
    assert frames[-1]["usage"] == {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}
    choice = frames[-1]["choices"][0]
    assert choice["delta" if stream else "message"]["content"] == "готово"
    if stream:
        assert frames[0]["choices"][0]["delta"]["reasoning_content"].startswith("[server-loop:")
        assert b"".join(sink.chunks).endswith(b"data: [DONE]\n\n")
    else:
        assert frames[-1]["object"] == "chat.completion"


def test_sequential_duplicate(tmp_path: Path) -> None:
    """Два вызова исполняются по порядку, повторный идентификатор не имеет эффекта."""
    upstream = Upstream([[tool("write_file", {"path": "a", "content": "old"}, "one"),
                          tool("apply_patch", {"path": "a", "target": "old", "replacement": "new"}, "two")],
                         [tool("write_file", {"path": "a", "content": "bad"}, "one")], []])
    result = ExecLoopRunner(upstream, ExecLoopToolRuntime()).run(context(tmp_path), {}, {}, Sink())
    assert result.ok and result.tool_calls_executed == 2
    assert (tmp_path / "a").read_text() == "new"
    messages = [m for m in upstream.requests[-1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in messages] == ["one", "two", "one"]
    assert [json.loads(m["content"])["ok"] for m in messages] == [True, True, False]
    assert json.loads(messages[-1]["content"])["error_code"] == "exec_loop_duplicate_call"


@pytest.mark.parametrize("budget", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_terminal_limits(tmp_path: Path, budget: bool, stream: bool) -> None:
    """Предел хода и предварительный бюджет дают ошибку без фиктивного stop."""
    limits = ExecLoopLimits(max_turns=3, model_context_tokens=1 if budget else 340000)
    upstream = Upstream([[tool("list_directory", {}, f"call-{i}")]
                         for i in range(limits.max_turns)])
    sink = Sink()
    outcome = ExecLoopRunner(upstream, ExecLoopToolRuntime()).run(
        replace(context(tmp_path, stream), limits=limits), {}, {}, sink)
    code = "exec_loop_context_budget_exceeded" if budget else "exec_loop_max_turns_exceeded"
    assert not outcome.ok and outcome.error_code == code and outcome.finish_reason is None
    expected_count = 0 if budget else limits.max_turns
    assert len(upstream.requests) == expected_count
    error = sink.frames()[-1]["error"]
    assert error == {"message": code, "type": code, "code": code,
                     "turns_executed": expected_count, "tool_calls_executed": expected_count}
    assert outcome.turns_executed == error["turns_executed"]
    assert outcome.tool_calls_executed == error["tool_calls_executed"]
    assert all(type(error[key]) is int and error[key] >= 0
               for key in ("turns_executed", "tool_calls_executed"))
    assert b'"finish_reason": "stop"' not in b"".join(sink.chunks)


@pytest.mark.parametrize("stream", [False, True])
def test_cancelled_before_first_turn(tmp_path: Path, stream: bool) -> None:
    """Отмена до первого хода возвращает нулевые счётчики в обоих wire-форматах."""
    upstream = Upstream([])
    sink = Sink()
    outcome = ExecLoopRunner(upstream, ExecLoopToolRuntime(), cancel_check=lambda: True).run(
        context(tmp_path, stream), {}, {}, sink)
    assert not outcome.ok and outcome.error_code == "exec_loop_cancelled"
    assert outcome.turns_executed == outcome.tool_calls_executed == 0
    assert upstream.requests == []
    assert sink.frames()[-1]["error"] == {
        "message": "exec_loop_cancelled", "type": "exec_loop_cancelled",
        "code": "exec_loop_cancelled", "turns_executed": 0, "tool_calls_executed": 0}


def test_zero_canon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Флаги серверного цикла не обходят запрет возможностей Zero-Canon."""
    monkeypatch.setenv("BRIDGE_EXEC_SERVER_LOOP_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_EXEC_CODER_UNRESTRICTED_ENABLED", "1")
    request = build_exec_request({"X-Exec-Profile": "coder"}, {}, review_profile_zc=True)
    decision = resolve_exec_plan(ExecPolicyInput(request, True, True, 1, None, None, None, None))
    assert decision.reject is not None
    assert (decision.reject.http_status, decision.reject.code) == (400, "zero_canon_capability_forbidden")


def test_credential_route_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Credential-маршрут проходит реальную авторизацию даже при выключенных флагах."""
    monkeypatch.setenv("BRIDGE_EXEC_SERVER_LOOP_ENABLED", "0")
    monkeypatch.setenv("BRIDGE_EXEC_CODER_UNRESTRICTED_ENABLED", "0")
    handler = SimpleNamespace(_exec_request=build_exec_request(
        {"X-Exec-Profile": "coder"}, {}, review_profile_zc=False), _send=Mock(), server=None)
    adapter = Mock()
    host = SimpleNamespace(PassthroughAdapter=type(adapter), flag_enabled=Mock(return_value=False))
    route = SimpleNamespace(handler=handler, host=host)
    authorize = Mock(wraps=authorize_route_execution)
    monkeypatch.setattr(exec_loop_facade, "authorize_route_execution", authorize)
    upstream, dispatch = Mock(), Mock()
    monkeypatch.setattr(passthrough_facade, "_passthrough", upstream)
    monkeypatch.setattr(passthrough_facade, "dispatch_route", dispatch)
    passthrough_facade._dispatch_attempt(route, adapter, None, SimpleNamespace(credential_ref="cred-1"))
    authorize.assert_called_once_with(route, adapter)
    assert handler._send.call_args.args[0] == 403
    assert handler._send.call_args.args[1]["error"]["code"] == "exec_profile_forbidden"
    upstream.assert_not_called()
    dispatch.assert_not_called()
    adapter.handle.assert_not_called()
    handler._exec_possible_effect = True
    assert passthrough_facade._replay_gate(route, None, Mock()) is False


@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize("zero_canon", [False, True])
def test_codex_policy(monkeypatch: pytest.MonkeyPatch, enabled: str, zero_canon: bool,
                      tmp_path: Path) -> None:
    """Codex соблюдает workspace-write и безусловный read-only для Zero-Canon."""
    monkeypatch.setenv("BRIDGE_EXEC_CODER_UNRESTRICTED_ENABLED", enabled)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "missing.json"))
    plan = ExecPlan("coder", "coder", "server", str(tmp_path), None, "scope", "grant", 1)
    thread = thread_policy_params(plan, zero_canon=zero_canon, suppress_tools=False)
    turn: Any = turn_policy_params(plan, zero_canon=zero_canon, suppress_tools=False)["sandboxPolicy"]
    expected = ("read-only", "readOnly") if zero_canon else (
        ("danger-full-access", "dangerFullAccess") if enabled == "1" else ("workspace-write", "workspaceWrite"))
    assert (thread["sandbox"], turn["type"]) == expected
    if zero_canon or enabled == "0":
        assert turn["networkAccess"] is False


def test_modularity() -> None:
    """Новые модули соблюдают M-MOD, существующие фасады сохраняют потолки."""
    root = Path(__file__).resolve().parents[1]
    paths = sorted((root / "core").glob("exec_loop_*.py"))
    assert len(paths) == 11
    forbidden_policy_io = {"os", "pathlib", "subprocess", "shutil", "tempfile",
                           "socket", "http", "urllib", "io"}
    for path in paths:
        source = path.read_text()
        tree = ast.parse(source)
        imported = {name.split(".")[0] for name in imports(tree, "core")}
        assert len(source.splitlines()) <= 300, path
        assert function_checks(tree, ast.parse("")) == [], path
        assert not imported & {"adapters", "server", "bridges", "dsh"}, path
        if path.name == "exec_loop_policy.py":
            assert not imported & forbidden_policy_io, path
    for name, ceiling in (("http_post_dispatch.py", 725), ("passthrough_facade.py", 348)):
        assert len((root / "core" / name).read_text().splitlines()) <= ceiling
