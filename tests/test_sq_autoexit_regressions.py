"""Регрессионные тесты исправлений SQ-проб и автоснятия карантина."""
from __future__ import annotations

import json
from inspect import signature
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from adapters.passthrough_adapter import PassthroughAdapter
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.muse_driver import MuseMspDriver
from adapters.stdio_drivers.muse_session_lifecycle import MuseRetainingDriver
from adapters.stdio_drivers.opencode_driver import OpenCodeAcpDriver
from adapters.stdio_drivers.qoder_driver import QoderAcpDriver
from core import session_affinity, sq_probe_runner
from core.exec_profile_claude_wire import build_claude_exec_argv
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_probe_contract import ProbeTarget, ProbeUnavailable, resolve_probe_effort
from core.sq_probe_http import build_passthrough_probe_request, completed_probe_response
from core.sq_probe_runner import IsolatedStdioProbeRunner, _execute_probe_turn, _ProbeAdapter
from core.sq_probe_senders import ConfiguredHttpProbeSender, _passthrough_chat_headers
from core.sq_probe_stdio import build_stdio_probe_request
from core.sq_transition import EventKind, PairHealthRecord, TransitionEvent, transition
from core.sq_types import ConfigSnapshot, HealthState, Outcome, PairKey, ProbeResult
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.probe_isolation_policy import (
    has_zero_canon_hooks, resolve_slot_profile_key, supports_isolated_probe, wrap_for_isolated_probe)
from core.stdio_resident.protocol_driver import (
    DriverCapabilities, StdioProbeIsolationProtocol, StreamJsonDriver)
from core.stdio_resident.rpc_drivers import AcpDriver
from tests.sq_test_support import sq_isolation as sq_isolation, sq_runtimes as sq_runtimes

PAIR = PairKey("probe-model", "probe-route")
FLEET = Path(__file__).resolve().parents[1] / "fleet.json"
PROVIDER_IDS = (
    "neuralwatt", "neuralwatt-flex", "neuralwatt-speed", "opencode-go", "opencode-go-claude",
    "opencode-go-step", "opencode-go-subq", "opencode-go-sub1", "opencode-go-sub2")
def _target(kind: str = "stdio_resident") -> ProbeTarget:
    return ProbeTarget(pair=PAIR, backend_kind=kind, enabled=True, epoch=1, deadline_s=1.0)
def _flag_value(argv: list[str], flag: str) -> str:
    assert flag in argv
    return argv[argv.index(flag) + 1]
def _completion(content: str, tools: bool = False) -> dict[str, object]:
    message: dict[str, object] = {"role": "assistant", "content": content}
    if tools:
        message["tool_calls"] = [{"id": "call-1", "type": "function", "function": {"name": "noop", "arguments": "{}"}}]
    return {"choices": [{"message": message, "finish_reason": "length"}]}
def _stdio_adapter(driver: object, *, preflight_ok: bool = True, qualify_ok: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        id="probe-route", kind="stdio_resident", config={}, host=None, max_concurrent=1, active_count=lambda: 0, _cli_argv=["cli"],
        get_models=lambda: [SimpleNamespace(id="probe-model")], _catalog_source=lambda: {"models": {"probe-model": {"efforts": ["low"]}}},
        preflight_check=lambda: preflight_ok, qualify=lambda: SimpleNamespace(ok=qualify_ok), _driver=driver)
def _ready(driver: object, *, preflight_ok: bool = True, qualify_ok: bool = True) -> bool:
    adapter = _stdio_adapter(driver, preflight_ok=preflight_ok, qualify_ok=qualify_ok)
    return IsolatedStdioProbeRunner(adapter).ready(_target())
class _PretendClaude:
    """Драйвер-самозванец с частично подходящими возможностями."""
    capabilities = DriverCapabilities(protocol_name="claude-stream-json")
    supports_probe_tool_suppression = True
    def build_zero_canon_env(self, *_args: object, **_kwargs: object) -> dict[str, str]:
        return {}
    def build_zero_canon_argv(self, argv: list[str], **_kwargs: object) -> list[str]:
        return list(argv)
    def slot_profile_key(self, options: dict[str, object]) -> str:
        return "tools-suppressed" if options.get("suppress_builtin_tools") else "default"
class _TurnResult(SimpleNamespace):
    """Синхронный runtime возвращает заданный результат без запуска процесса."""
    def __getattr__(self, _name: str) -> _TurnResult:
        return self
    def __call__(self, *_args: object, **_kwargs: object) -> _TurnResult:
        return self
def _turn_kwargs(result: dict[str, object], binding_cancelled: Event) -> dict[str, object]:
    runtime = _TurnResult(text="OK", reasoning="", **result)
    values = {"target": _target(), "binding_cancelled": binding_cancelled}
    return {name: values.get(name, Event() if "cancel" in name else runtime)
            for name in signature(_execute_probe_turn).parameters}
def test_passthrough_request_has_no_identity() -> None:
    """HTTP-проба не переносит идентификаторы постоянной сессии."""
    payload = build_passthrough_probe_request(_target("passthrough"))
    assert set(payload) == {"model", "max_tokens", "messages", "stream"}
    assert payload["max_tokens"] == 1
    assert payload.keys().isdisjoint({"session_affinity", "prompt_cache_key", "session_id", "conversation_id"})
@pytest.mark.parametrize("canonical", [True, False])
def test_passthrough_headers_are_fresh_and_private(canonical: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Все passthrough-провайдеры получают свежие служебные сессии."""
    fleet = json.loads(FLEET.read_text(encoding="utf-8"))
    providers = {pid: cfg for pid, cfg in fleet["backends"].items() if pid in PROVIDER_IDS and isinstance(cfg, dict) and cfg.get("per_request_headers")}
    assert set(providers) == set(PROVIDER_IDS)
    monkeypatch.setenv("BRIDGE_STABLE_SESSION_AFFINITY_ENABLED", "1")
    monkeypatch.setattr(session_affinity, "_canonical_enabled", lambda: canonical)
    for pid, cfg in providers.items():
        if isinstance(cfg.get("api_key_env"), str):
            monkeypatch.setenv(cfg["api_key_env"], "test-key")
        adapter = PassthroughAdapter(pid, cfg, lambda: {"models": {}})
        adapter._upstream_key = "test-key"
        adapter._read_json_headers = lambda: {}
        raw = json.dumps(build_passthrough_probe_request(_target("passthrough"))).encode()
        first = _passthrough_chat_headers(adapter, raw)
        second = _passthrough_chat_headers(adapter, raw)
        assert first["x-opencode-session"]
        assert first["x-opencode-session"] != second["x-opencode-session"]
        lower_keys = {key.lower() for key in first}
        assert "x-dsh-chat-id" not in lower_keys
        assert "x-session-id" not in lower_keys
@pytest.mark.parametrize(("raw_body", "expected"), [
    (json.dumps(_completion("OK", False)), True), (json.dumps(_completion("", False)), False),
    (json.dumps(_completion("OK", True)), False),
    ('data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\ndata: [DONE]\n', True),
    ("[1]", False), ('{"error":"boom"}', False), ('{"choices":["bad"]}', False),
    ('{"choices":[{"message":"bad","finish_reason":"stop"}]}', False)])
def test_completed_probe_response(raw_body: str, expected: bool) -> None:
    """Успешна только непустая текстовая проба без вызовов инструментов."""
    assert completed_probe_response(raw_body) is expected
@pytest.mark.parametrize(("overrides", "expected"), [
    ({}, True), ({"kind": "other"}, False),
    ({"_uses_responses_api": lambda: True}, False), ({"_port": 9882}, False),
    ({"config": {"api_key_env": "K"}}, False),
    ({"config": {"api_key_env": "K"}, "_upstream_key": "k"}, True)])
def test_passthrough_sender_ready_guards(overrides: dict[str, object], expected: bool) -> None:
    """Готовность учитывает протокол, self-loop и обязательную авторизацию."""
    attrs = dict(kind="passthrough", _uses_responses_api=lambda: False, _port=8000, host=SimpleNamespace(PORT=9882), config={}, _upstream_key="",
                 max_concurrent=1, active_count=lambda: 0, get_models=lambda: [SimpleNamespace(id="probe-model")],
                 _catalog_source=lambda: {"models": {"probe-model": {}}}, _configure_endpoint=lambda: None)
    attrs.update(overrides)
    assert ConfiguredHttpProbeSender(SimpleNamespace(**attrs)).ready(_target("passthrough")) is expected
def test_stdio_runner_ready_respects_cancel_events() -> None:
    """Отмена цели или binding запрещает запуск пробы."""
    runner = IsolatedStdioProbeRunner(_stdio_adapter(ClaudeStreamJsonDriver()))
    t = _target()
    assert runner.ready(t) is True
    t.cancel_event.set()
    assert runner.ready(t) is False
    t2 = _target()
    runner.cancel_event.set()
    assert runner.ready(t2) is False
def test_execute_probe_turn_validates_cancel_and_result() -> None:
    """Отмена, неполное завершение и пустой ответ отклоняются."""
    binding_cancelled = Event()
    binding_cancelled.set()
    valid = dict(state="done", rc=0, tool_calls=[])
    with pytest.raises(ProbeUnavailable, match="probe_binding_removed"):
        _execute_probe_turn(**_turn_kwargs(valid, binding_cancelled))
    for changes in ({"state": "err"}, {"rc": 1}, {"tool_calls": [{"id": "1"}]}):
        with pytest.raises(OSError, match="probe_turn_incomplete"):
            _execute_probe_turn(**_turn_kwargs(valid | changes, Event()))
    empty = _turn_kwargs(valid, Event())
    for value in empty.values():
        if isinstance(value, _TurnResult):
            value.text = " "
    with pytest.raises(OSError, match="probe_turn_empty"):
        _execute_probe_turn(**empty)
    reasoning = _turn_kwargs(valid, Event())
    for value in reasoning.values():
        if isinstance(value, _TurnResult):
            value.text, value.reasoning = "", "ok"
    assert _execute_probe_turn(**reasoning) == (0, "")
def test_claude_probe_options_are_managed() -> None:
    """CLI-проба Claude не получает HTTP-параметры и подавляет инструменты."""
    probe = _ProbeAdapter("claude-p", {"protocol": "claude-stream-json"}, lambda: {"models": {}}, cli_argv=["claude"])
    probe._driver = ClaudeStreamJsonDriver()
    try:
        probe.configure_probe(_target(), Event())
        assert "max_tokens" not in probe._options
        assert probe._options["suppress_builtin_tools"] is True
    finally:
        probe.shutdown(timeout_s=0.1)
def test_claude_wire_drops_probe_only_flags() -> None:
    """Управляемая CLI-проводка отбрасывает служебные флаги пробы."""
    argv = build_claude_exec_argv(["claude"], {"max_tokens": 1, "zero_canon": True, "ephemeral": True,
        "slot_profile": "tools-suppressed", "effort": "low"}, lambda _argv, _flag: False, suppress_tools=True)
    for flag in ("--max-tokens", "--zero-canon", "--ephemeral", "--slot-profile"):
        assert flag not in argv
    assert _flag_value(argv, "--tools") == ""
    assert _flag_value(argv, "--effort") == "low"
@pytest.mark.parametrize("driver", [ClaudeStreamJsonDriver(), QoderAcpDriver(), CodexAppServerV2Driver()])
def test_isolated_probe_policy_accepts_three_drivers(driver: object) -> None:
    """Политика допускает ровно три класса изолированных драйверов."""
    assert supports_isolated_probe(driver) is True
    assert _ready(driver) is True
    assert resolve_slot_profile_key(driver, {"suppress_builtin_tools": True}) == "tools-suppressed"
    assert resolve_slot_profile_key(driver, {"suppress_builtin_tools": False}) == "default"
    wrapped = wrap_for_isolated_probe(driver)
    assert wrapped.slot_profile_key({"suppress_builtin_tools": True}) == "tools-suppressed"
    assert isinstance(wrapped, StdioProbeIsolationProtocol)
@pytest.mark.parametrize("missing_hook", ("build_zero_canon_env", "build_zero_canon_argv"))
def test_isolated_probe_policy_rejects_partial_zero_canon_hooks(
    missing_hook: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Допущенная identity не компенсирует неполный набор Zero-Canon хуков."""
    driver = ClaudeStreamJsonDriver()
    monkeypatch.setattr(driver, missing_hook, None)
    remaining_hook = "build_zero_canon_argv" if missing_hook == "build_zero_canon_env" else "build_zero_canon_env"
    assert has_zero_canon_hooks(SimpleNamespace(**{remaining_hook: lambda *_args: None})) is False
    assert has_zero_canon_hooks(driver) is False
    assert supports_isolated_probe(driver) is False
    assert resolve_slot_profile_key(driver, {"suppress_builtin_tools": True}) is None
    with pytest.raises(RuntimeError):
        wrap_for_isolated_probe(driver)
    assert _ready(driver) is False
def test_codex_probe_wraps_before_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex оборачивается до конструирования резидентного runtime."""
    seen: list[object] = []
    class _Runtime:
        """Фиксирует драйвер без запуска резидентного процесса."""
        def __init__(self, pool: object, driver: object, config: object) -> None:
            del pool, config
            seen.append(driver)
        def __getattr__(self, _name: str) -> object:
            return lambda *_args, **_kwargs: True
    monkeypatch.setattr(sq_probe_runner, "ResidentBridgeRuntime", _Runtime)
    probe = _ProbeAdapter("codex", {"protocol": "codex-app-server"}, lambda: {"models": {}}, cli_argv=["codex"])
    probe._driver = CodexAppServerV2Driver()
    try:
        probe.configure_probe(_target(), Event())
        assert seen
        assert seen[0].slot_profile_key({"suppress_builtin_tools": True}) == "tools-suppressed"
    finally:
        probe.shutdown(timeout_s=0.1)
@pytest.mark.parametrize("driver", [
    MuseRetainingDriver(), MuseMspDriver(), OpenCodeAcpDriver(), StreamJsonDriver(),
    AgyStreamJsonDriver(), AcpDriver(), _PretendClaude()])
def test_isolated_probe_policy_rejects_other_drivers(driver: object) -> None:
    """Неизвестные и частично совместимые драйверы отклоняются fail-closed."""
    assert supports_isolated_probe(driver) is False
    assert resolve_slot_profile_key(driver, {"suppress_builtin_tools": True}) is None
    with pytest.raises(RuntimeError):
        wrap_for_isolated_probe(driver)
    assert _ready(driver) is False
def test_claude_preflight_and_qualification_fail_closed() -> None:
    """Claude не готов при отрицательном preflight или квалификации."""
    driver = ClaudeStreamJsonDriver()
    assert _ready(driver, preflight_ok=False) is False
    assert _ready(driver, qualify_ok=False) is False
def test_zero_canon_really_suppresses_tools(tmp_path: Path) -> None:
    """Zero-canon фактически отключает инструменты у всех трёх драйверов."""
    claude = ClaudeStreamJsonDriver().build_zero_canon_argv(["claude"], effort="")
    assert _flag_value(claude, "--tools") == ""
    assert "--strict-mcp-config" in claude
    assert "--disable-slash-commands" in claude
    assert "--effort" not in claude
    qoder = QoderAcpDriver().build_zero_canon_argv(["qodercli"], effort="")
    assert _flag_value(qoder, "--tools") == ""
    assert "--strict-mcp-config" in qoder
    codex = CodexAppServerV2Driver()
    env = codex.build_zero_canon_env({"PATH": "/usr/bin", "HOME": str(tmp_path)}, str(tmp_path / "zc"))
    config = (Path(env["CODEX_HOME"]) / "config.toml").read_text(encoding="utf-8")
    assert 'web_search = "disabled"' in config
    assert "project_doc_max_bytes = 0" in config
    assert "model_reasoning_effort" not in codex.build_zero_canon_argv(["codex", "app-server"], effort="")
@pytest.mark.parametrize(("catalog", "expected"), [
    ({"efforts": ["high", "minimal", "low"]}, "minimal"), ({"efforts": ["high", "low"]}, "low"),
    ({"efforts": ["off", "low"]}, ""), ({"efforts": ["none", "low"]}, ""),
    ({"efforts": ["xhigh", "medium"]}, "medium"),
    ({"default_effort": "low"}, "low"), ({"default_effort": "off"}, ""),
    ({"default_effort": "none"}, ""), ({"efforts": None, "default_effort": None}, ""), (None, "")])
def test_resolve_probe_effort_valid_catalogs(catalog: object, expected: str) -> None:
    assert resolve_probe_effort(catalog) == expected
@pytest.mark.parametrize("catalog", [
    {"efforts": "low", "default_effort": "low"}, {"efforts": {"low"}, "default_effort": "low"},
    {"efforts": {}, "default_effort": "low"}, {"efforts": 123, "default_effort": "low"},
    {"efforts": [], "default_effort": "low"}, {"efforts": [" ", ""], "default_effort": "low"},
    {"efforts": ["invalid-effort"]}, {"efforts": ["", "low"]},
    {"efforts": [123, "low"]}, {"efforts": [None, "low"]}, {"default_effort": "invalid"},
    {"default_effort": ""}, {"default_effort": "  "}, {"default_effort": 123}])
def test_resolve_probe_effort_fails_closed(catalog: object) -> None:
    with pytest.raises(ProbeUnavailable, match="probe_effort_unavailable"):
        resolve_probe_effort(catalog)
def test_stdio_probe_effort_uses_catalog_or_empty() -> None:
    target = _target()
    assert build_stdio_probe_request(target, {"efforts": ["high", "low"]})["effort"] == "low"
    assert build_stdio_probe_request(target)["effort"] == ""
def test_autoexit_requires_successful_probe(
    sq_isolation: object, sq_runtimes: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Карантин снимается только успешной пробой и сбрасывает отказы."""
    del sq_isolation
    cfg = ConfigSnapshot(enabled=True, failure_threshold=1, quarantine_ttl_s=300.0, probe_interval_s=0.0)
    q_rec = PairHealthRecord(pair=PAIR, state=HealthState.QUARANTINED, consecutive_failures=5, quarantine_until_s=400.0, epoch=1)
    expired, _ = transition(q_rec, TransitionEvent(EventKind.QUARANTINE_EXPIRED, at_s=500.0), cfg)
    assert expired.state is HealthState.QUARANTINED
    res, _ = transition(q_rec, TransitionEvent(EventKind.PROBE_RESULT, at_s=501.0, epoch=1, outcome=Outcome.SUCCESS), cfg)
    assert res.state is HealthState.LIVE and res.consecutive_failures == 0
    monkeypatch.setenv("BRIDGE_SQ_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_SQ_FAILURE_THRESHOLD", "1")
    monkeypatch.setenv("BRIDGE_SQ_PROBE_INTERVAL_S", "0")
    rt = SlidingQuarantineRuntime()
    sq_runtimes.append(rt)
    rt.register_transport(PAIR.transport_id, "stdio_resident", SimpleNamespace(ready=lambda _target: False, probe=lambda *_a: None))
    rt.record_outcome(PAIR, Outcome.FAIL_429, 100.0)
    assert rt.tick(500.0) == 0
    assert rt.owner.snapshot(PAIR).state is HealthState.QUARANTINED
    success = SimpleNamespace(kind="stdio_resident", ready=lambda _target: True, probe=lambda target, now_s: ProbeResult(target.pair, target.epoch, Outcome.SUCCESS, now_s))
    rt.register_transport(PAIR.transport_id, "stdio_resident", success)
    assert rt.tick(501.0) == 1
    assert rt.owner.snapshot(PAIR).state is HealthState.LIVE
