"""Регрессионные тесты фиксов AGY-моста и MultiTool-тулинга (1.5.27).

Покрывает 5 ключевых инвариантов:
1. Дефолтное включение chunk framing (`AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED`)
   + хвостовой reminder `<tool_call>` на финальном чанке в `emulate`-режиме + kill-switch.
2. Изоляция `emulate`-режима (`--settings` с `toolPermission: request-review`,
   `allowNonWorkspaceAccess: false`, `trustedWorkspaces: []`, `permissions.allow: []`),
   пустой `0o555` CWD без поломки session key, и отсутствие несовместимого флага `--tools`.
3. Сохранение и проброс Phase A `init` в `lossless_streaming_delivery` (`_tail.bind(cid)` + replay).
4. Preflight живого каталога (`_LIVE_CATALOG_PROBE` + kill-switch) и `tool_trace_channel == "reasoning"`.
5. Актуальность каталогов `fleet.json` / `bridges/agy-bridge/fleet.json` под `agy.real 1.5.27`,
   запрет `off` для `gemini-4-carbon`, честные заголовки `X-Effort-*` при passthrough-клампе.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = ROOT / "bridges" / "agy-bridge"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from agy_runtime import emulate_isolation  # noqa: E402
from agy_runtime.chunk_delivery_adapter import ChunkDeliveryResult  # noqa: E402
from agy_runtime.effort_reject_fallback import preflight_agy_request  # noqa: E402
from agy_runtime.lossless_delivery_sync import LosslessDeliveryChannel  # noqa: E402
from agy_runtime.lossless_streaming_delivery import (  # noqa: E402
    FinalTurnContext,
    _make_phase_a_init_forwarder,
    stream_final_turn,
)
from agy_runtime.process_admission_guard import ProcessAdmissionGuard  # noqa: E402
from core.agy_catalog_probe import AgyCatalogProbe, CatalogScope  # noqa: E402
from core.effort_errors import EffortBelowFloorError  # noqa: E402
from core.effort_policy import clamp_effort_downward  # noqa: E402
from core.lossless_chunk_framing import (  # noqa: E402
    FLAG_CHUNK_FRAMING,
    is_chunk_framing_enabled,
    iter_framed_ndjson_frames,
    unwrap_framed_chunk_text,
)
from core.lossless_contracts import LosslessLimits  # noqa: E402
from core.lossless_delivery_policy import ChunkDeliveryOptions, DeliveryHooks  # noqa: E402
from core.lossless_fsm import SessionState  # noqa: E402
from core.passthrough_facade import PassthroughCall, serve_passthrough  # noqa: E402


def _load_agy_bridge_server() -> Any:
    name = "agy_bridge_server_multitool_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, BRIDGE_DIR / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# --- 1. Chunk framing default-ON + tool_emulation tail reminder ---


def test_chunk_framing_enabled_by_default_with_kill_switch() -> None:
    assert is_chunk_framing_enabled({}) is True
    assert is_chunk_framing_enabled({FLAG_CHUNK_FRAMING: ""}) is True
    assert is_chunk_framing_enabled({FLAG_CHUNK_FRAMING: "1"}) is True
    for off_val in ("0", "false", "FALSE", "no", "off", " Off "):
        assert is_chunk_framing_enabled({FLAG_CHUNK_FRAMING: off_val}) is False


def test_chunk_framing_appends_tool_emulation_reminder_only_on_multi_chunk_final() -> None:
    safe_bytes = 2048
    prompt = ("Раздел контекста с кириллицей и описанием инструментов.\n" * 120).strip()
    frames = list(
        iter_framed_ndjson_frames(
            prompt,
            safe_frame_bytes=safe_bytes,
            nonce="abc12345",
            framing_enabled=True,
            tool_emulation=True,
        )
    )
    assert len(frames) >= 3
    reconstructed: list[str] = []
    for idx, frame in enumerate(frames):
        assert len(frame.ndjson_bytes) <= safe_bytes
        raw_content = json.loads(frame.ndjson_bytes.decode("utf-8"))["message"]["content"][0]["text"]
        if idx < len(frames) - 1:
            assert "<tool_call>" not in raw_content
        else:
            assert "<tool_call>" in raw_content
        reconstructed.append(unwrap_framed_chunk_text(raw_content))
    assert "".join(reconstructed) == prompt


def test_chunk_framing_no_reminder_when_tool_emulation_false_or_single_chunk() -> None:
    prompt_multi = ("Длинный текст без эмуляции инструментов.\n" * 120).strip()
    frames_no_emu = list(
        iter_framed_ndjson_frames(
            prompt_multi,
            safe_frame_bytes=2048,
            nonce="deadbeef",
            framing_enabled=True,
            tool_emulation=False,
        )
    )
    assert len(frames_no_emu) >= 2
    for frame in frames_no_emu:
        content = json.loads(frame.ndjson_bytes.decode("utf-8"))["message"]["content"][0]["text"]
        assert "<tool_call>" not in content

    frames_single = list(
        iter_framed_ndjson_frames(
            "Короткий запрос",
            safe_frame_bytes=4096,
            nonce="deadbeef",
            framing_enabled=True,
            tool_emulation=True,
        )
    )
    assert len(frames_single) == 1
    single_content = json.loads(frames_single[0].ndjson_bytes.decode("utf-8"))["message"]["content"][0]["text"]
    assert "<tool_call>" not in single_content


# --- 2. Emulate isolation (--settings + empty CWD + no --tools) ---


def test_emulate_isolation_settings_and_kill_switch() -> None:
    assert emulate_isolation.is_emulate_settings_isolation_enabled({}) is True
    for off_val in ("0", "false", "no", "off"):
        assert (
            emulate_isolation.is_emulate_settings_isolation_enabled(
                {emulate_isolation.FLAG_EMULATE_SETTINGS_ISOLATION: off_val}
            )
            is False
        )

    raw_no_att = emulate_isolation.resolve_emulate_settings_arg(
        mode="emulate", zero_canon=False, has_attachments=False, environ={}
    )
    assert raw_no_att is not None
    parsed_no_att = json.loads(raw_no_att)
    assert parsed_no_att["toolPermission"] == "request-review"
    assert parsed_no_att["allowNonWorkspaceAccess"] is False
    assert parsed_no_att["trustedWorkspaces"] == []
    assert parsed_no_att["permissions"] == {"allow": []}

    raw_with_att = emulate_isolation.resolve_emulate_settings_arg(
        mode="emulate", zero_canon=False, has_attachments=True, environ={}
    )
    assert raw_with_att is not None
    parsed_with_att = json.loads(raw_with_att)
    assert parsed_with_att["allowNonWorkspaceAccess"] is False
    assert parsed_with_att["trustedWorkspaces"] == []
    assert "toolPermission" not in parsed_with_att

    assert (
        emulate_isolation.resolve_emulate_settings_arg(
            mode="agent", zero_canon=False, has_attachments=False, environ={}
        )
        == ""
    )
    assert (
        emulate_isolation.resolve_emulate_settings_arg(
            mode="emulate",
            zero_canon=False,
            has_attachments=False,
            environ={emulate_isolation.FLAG_EMULATE_SETTINGS_ISOLATION: "0"},
        )
        == ""
    )


def test_emulate_empty_cwd_policy() -> None:
    assert (
        emulate_isolation.should_use_emulate_empty_cwd(
            emulate_tools=True, zero_canon=False, has_attachments=False, environ={}
        )
        is True
    )
    assert (
        emulate_isolation.should_use_emulate_empty_cwd(
            emulate_tools=True, zero_canon=False, has_attachments=True, environ={}
        )
        is False
    )
    assert (
        emulate_isolation.should_use_emulate_empty_cwd(
            emulate_tools=False, zero_canon=False, has_attachments=False, environ={}
        )
        is False
    )
    assert (
        emulate_isolation.should_use_emulate_empty_cwd(
            emulate_tools=True,
            zero_canon=False,
            has_attachments=False,
            environ={emulate_isolation.FLAG_EMULATE_SETTINGS_ISOLATION: "0"},
        )
        is False
    )


def test_agy_run_argv_omits_unsupported_tools_flag_and_passes_emulate_and_plan_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F-019: поведенческий тест сборки argv в Run.__init__ для emulate и plan+restrict_tools."""
    srv = _load_agy_bridge_server()
    captured_cmds: list[list[str]] = []

    class _StopAfterCapture(Exception):
        pass

    def _fake_start_run_process(_run: Any, ctx: Any) -> float:
        captured_cmds.append(list(ctx.cmd))
        raise _StopAfterCapture()

    monkeypatch.setattr(srv, "_launcher", lambda: "/usr/bin/true")
    monkeypatch.setattr(srv, "start_run_process", _fake_start_run_process)
    monkeypatch.setattr(
        srv,
        "resolve_turn_runtime",
        lambda req: SimpleNamespace(
            decision_kind="host",
            reason="",
            effective_cwd=str(tmp_path),
            conv_dir=tmp_path,
            brain_dir=tmp_path,
            extra_env={},
        ),
    )

    # 1. mode=emulate -> --settings с request-review и без --tools
    monkeypatch.delenv("AGY_BRIDGE_RESTRICT_TOOLS_IN_PLAN", raising=False)
    monkeypatch.delenv(emulate_isolation.FLAG_EMULATE_SETTINGS_ISOLATION, raising=False)
    with pytest.raises(_StopAfterCapture):
        srv.Run("hello", "gemini-4-neon", "low", "request", "", "tag=test", mode="emulate")
    cmd_emulate = captured_cmds[-1]
    assert "--tools" not in cmd_emulate
    assert "--dangerously-skip-permissions" not in cmd_emulate
    assert "--settings" in cmd_emulate
    emulate_cfg = json.loads(cmd_emulate[cmd_emulate.index("--settings") + 1])
    assert emulate_cfg["toolPermission"] == "request-review"
    assert emulate_cfg["allowNonWorkspaceAccess"] is False

    # 2. mode=plan + AGY_BRIDGE_RESTRICT_TOOLS_IN_PLAN=1 -> --settings вместо --tools ""
    monkeypatch.setenv("AGY_BRIDGE_RESTRICT_TOOLS_IN_PLAN", "1")
    with pytest.raises(_StopAfterCapture):
        srv.Run("hello", "gemini-4-neon", "low", "request", "", "tag=test", mode="plan")
    cmd_plan_restricted = captured_cmds[-1]
    assert "--tools" not in cmd_plan_restricted
    assert "--dangerously-skip-permissions" not in cmd_plan_restricted
    assert "--settings" in cmd_plan_restricted
    plan_cfg = json.loads(cmd_plan_restricted[cmd_plan_restricted.index("--settings") + 1])
    assert plan_cfg["toolPermission"] == "request-review"

    # 3. mode=plan + AGY_BRIDGE_RESTRICT_TOOLS_IN_PLAN=0 -> без --settings и без --tools
    monkeypatch.setenv("AGY_BRIDGE_RESTRICT_TOOLS_IN_PLAN", "0")
    with pytest.raises(_StopAfterCapture):
        srv.Run("hello", "gemini-4-neon", "low", "request", "", "tag=test", mode="plan")
    cmd_plan_open = captured_cmds[-1]
    assert "--tools" not in cmd_plan_open
    assert "--settings" not in cmd_plan_open


# --- 3. Phase A init capture + _tail.bind(cid) + Phase B replay ---


def test_phase_a_init_forwarder_binds_tail_and_replays_first_in_phase_b() -> None:
    bound_cids: list[str] = []
    class _FakeTail:
        def bind(self, cid: str) -> None:
            bound_cids.append(cid)
    cid = "12345678-1234-4123-8123-123456789abc"
    init_line = json.dumps({"event": "init", "init": {"conversation_id": cid}}) + "\n"
    run = SimpleNamespace(
        _tail=_FakeTail(),
        _phase_a_init_line=None,
        _lossless_result=None,
        proc=SimpleNamespace(poll=lambda: None),
    )
    on_line = _make_phase_a_init_forwarder(run)
    on_line(json.dumps({"event": "message", "role": "assistant", "content": "ACK"}) + "\n")
    assert bound_cids == []
    assert run._phase_a_init_line is None
    on_line(init_line)
    assert bound_cids == [cid]
    assert run._phase_a_init_line == init_line
    # Повторный init не перезаписывает первый
    on_line(json.dumps({"event": "init", "init": {"conversation_id": "ffffffff-ffff-4fff-8fff-ffffffffffff"}}) + "\n")
    assert bound_cids == [cid]
    assert run._phase_a_init_line == init_line
    channel = LosslessDeliveryChannel()
    channel.publish(
        ChunkDeliveryResult(
            ok=True,
            state=SessionState.AWAITING_ACK,
            chunks_delivered=2,
            stdout_lines=(),
            anchor_committed=True,
        )
    )
    guard = ProcessAdmissionGuard()
    limits = LosslessLimits(lossless_enabled=True, safe_frame_bytes=65536, max_chunks=8)
    opts = ChunkDeliveryOptions(
        chunk_ack_timeout_s=5.0,
        request_id="req_init_replay",
        log_fn=lambda _m: None,
        epoch=1,
        hooks=DeliveryHooks(),
    )
    ctx = FinalTurnContext(channel, guard, limits, opts, 3)
    phase_b_lines = [
        json.dumps({"type": "message", "role": "assistant", "content": "final answer"}) + "\n",
        json.dumps({"type": "result", "status": "success"}) + "\n",
    ]
    out = list(stream_final_turn(run, lambda _r: iter(phase_b_lines), ctx, wait_timeout_s=1.0))
    assert out[0] == init_line
    assert out[1:] == phase_b_lines
    assert run._phase_a_init_line is None
    assert run._phase_a_cid == ""
    # F-025 + F-009: сбой bind_fn не роняет Phase A, а состояние чистится даже при ошибке доставки
    class _BrokenTail:
        def bind(self, _cid: str) -> None:
            raise RuntimeError("tail bind failed")
    run_err = SimpleNamespace(
        _tail=_BrokenTail(),
        _phase_a_init_line=None,
        _phase_a_cid="",
        _lossless_result=None,
        proc=SimpleNamespace(poll=lambda: None),
    )
    _make_phase_a_init_forwarder(run_err)(init_line)
    assert run_err._phase_a_init_line == init_line
    assert run_err._phase_a_cid == cid
    fail_ch = LosslessDeliveryChannel()
    fail_ch.publish(
        ChunkDeliveryResult(
            ok=False,
            state=SessionState.FAILED,
            chunks_delivered=0,
            stdout_lines=(),
            anchor_committed=False,
            reason="chunk_ack_timeout",
        )
    )
    fail_ctx = FinalTurnContext(fail_ch, guard, limits, opts, 3)
    assert list(stream_final_turn(run_err, lambda _r: iter(()), fail_ctx, wait_timeout_s=1.0)) == []
    assert run_err._phase_a_init_line is None
    assert run_err._phase_a_cid == ""


# --- 4. Live catalog preflight + tool_trace_channel default ---


def test_runtime_flags_tool_trace_channel_defaults_to_reasoning() -> None:
    srv = _load_agy_bridge_server()
    assert srv._RuntimeFlags().tool_trace_channel == "reasoning"


def test_live_catalog_preflight_blocks_retired_model_and_falls_back_on_probe_error() -> None:
    scope = CatalogScope(
        execution_kind="host",
        slot_id=None,
        binary_fingerprint="55432efe2bd326182fcdba1d7492a31e2e5b10ce8282beee6e3951e25131ffd3",
        config_generation="gen-1",
    )
    live_stdout = "\n".join(
        [
            "gemini-4-neon-low",
            "gemini-4-neon-medium",
            "gemini-4-neon-high",
            "gemini-4-neon-xhigh",
            "gemini-4-carbon-low",
            "gemini-4-carbon-medium",
            "gemini-4-carbon-high",
        ]
    )
    ok_probe = AgyCatalogProbe(runner=lambda _s, _t, _m: (0, live_stdout))
    # Неизвестная/выведенная модель режется 503 fail-fast до spawn
    adm_retired = preflight_agy_request(
        model_id="gemini-4-argon",
        requested_effort="high",
        scope=scope,
        probe=ok_probe,
        static_policy={"efforts": ["low", "medium", "high"], "default_effort": "high"},
    )
    assert adm_retired.allowed is False
    assert adm_retired.http_status == 503
    assert adm_retired.error_type == "model_unavailable"
    # gemini-4-carbon + off режется 400
    adm_carbon_off = preflight_agy_request(
        model_id="gemini-4-carbon",
        requested_effort="off",
        scope=scope,
        probe=ok_probe,
        static_policy={"efforts": ["low", "medium", "high"], "default_effort": "high"},
    )
    assert adm_carbon_off.allowed is False
    assert adm_carbon_off.http_status == 400
    assert adm_carbon_off.error_type == "unsupported_reasoning_effort"
    # Валидный запрос проходит
    adm_neon_ok = preflight_agy_request(
        model_id="gemini-4-neon",
        requested_effort="xhigh",
        scope=scope,
        probe=ok_probe,
        static_policy={"efforts": ["low", "medium", "high", "xhigh"], "default_effort": "high"},
    )
    assert adm_neon_ok.allowed is True
    assert adm_neon_ok.effective_effort == "xhigh"
    # При ошибке probe — безопасный fallback на static_policy
    err_probe = AgyCatalogProbe(runner=lambda _s, _t, _m: (1, "boom"))
    adm_fallback = preflight_agy_request(
        model_id="gemini-4-neon",
        requested_effort="high",
        scope=scope,
        probe=err_probe,
        static_policy={"efforts": ["low", "medium", "high", "xhigh"], "default_effort": "high"},
    )
    assert adm_fallback.allowed is True
    assert adm_fallback.catalog_status == "error"


# --- 5. Catalog 1.5.27 parity + passthrough effort clamp headers ---


def test_agy_and_root_catalogs_match_1_5_27_and_reject_retired_and_carbon_off() -> None:
    agy_fleet = json.loads((BRIDGE_DIR / "fleet.json").read_text(encoding="utf-8"))
    tech = agy_fleet["technical_ref"]
    assert tech["agy_version"] == "1.5.27"
    assert (
        tech["agy_binary_sha256"]
        == "55432efe2bd326182fcdba1d7492a31e2e5b10ce8282beee6e3951e25131ffd3"
    )
    agy_by_id = {m["id"]: m for m in agy_fleet["models"]}
    for retired in (
        "gemini-4-argon",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
        "gemini-3.1-pro",
        "gpt-oss-120b",
    ):
        assert retired not in agy_by_id
    neon = agy_by_id["gemini-4-neon"]
    assert "image" in neon["input"]
    assert neon["images"]["status"] == "confirmed"
    assert neon["images"]["method"] == "workspace-read"
    carbon = agy_by_id["gemini-4-carbon"]
    assert carbon["efforts"] == ["low", "medium", "high"]
    assert "off" not in carbon["efforts"]
    root_fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    root_by_id = {m["id"]: m for m in root_fleet["models"]}
    assert "gemini-4-argon" not in root_by_id
    assert root_by_id["gemini-4-carbon"]["efforts"] == ["low", "medium", "high"]
    aliases = root_fleet["aliases"]
    for dead_alias in (
        "gemini-4-argon-low",
        "gemini-4-argon-medium",
        "gemini-4-argon-high",
        "gemini-pro-orchestrator-low",
        "gemini-pro-orchestrator-neon-xhigh",
        "gemini-3.8-flash-low",
        "gemini-3.8-flash-agy-high",
    ):
        assert dead_alias not in aliases
    with pytest.raises(EffortBelowFloorError):
        clamp_effort_downward(
            "off",
            tuple(root_by_id["gemini-4-carbon"]["efforts"]),
            "high",
        )
    effective, was_clamped = clamp_effort_downward(
        "xhigh",
        tuple(root_by_id["gemini-4-carbon"]["efforts"]),
        "high",
    )
    assert effective == "high"
    assert was_clamped is True


def test_passthrough_facade_emits_honest_effort_clamp_headers() -> None:
    captured_headers: list[tuple[str, str]] = []
    class _FakeSink:
        status = 200
        _client_gone_flag = False
        def __init__(self, _handler: Any, extra_headers: list[tuple[str, str]] | None = None) -> None:
            captured_headers.extend(extra_headers or ())
            self.accepts_presend_errors = False
            self.presend_deadline = None
        def error_type(self) -> str:
            return ""
    class _FakeLease:
        def record_success(self, *_a: Any, **_kw: Any) -> None:
            return None
        def record_failure(self, *_a: Any, **_kw: Any) -> None:
            return None
        def record_discard(self, *_a: Any, **_kw: Any) -> None:
            return None
    class _FakeAdapter:
        id = "agy"
        limits = None
        def handle(self, **_kw: Any) -> None:
            return None
    class _FakeRegistry:
        def register(self, *_a: Any, **_kw: Any) -> None:
            return None
        def finish(self, *_a: Any, **_kw: Any) -> None:
            return None
    handler = SimpleNamespace(
        path="/v1/chat/completions",
        _trace=SimpleNamespace(request_id="req_clamp_1", subagent_id=""),
        _transport_attempt=None,
        headers={},
        _request_meta=None,
        _telemetry_meta=lambda **_kw: None,
        _trace_log_fields=lambda: "req=req_clamp_1",
        _client_ip=lambda: "127.0.0.1",
        _record_telemetry=lambda *_a, **_kw: None,
        _current_lease=lambda: _FakeLease(),
        _telemetry_passthrough_done=lambda *_a, **_kw: None,
    )
    host = SimpleNamespace(
        FLAG_TELEMETRY="telemetry",
        TURN_MANAGER=None,
        PENALTY_TRACKER=None,
        _trace_headers=lambda _t: [("X-Request-Id", "req_clamp_1")],
        _strip_passthrough_env=lambda raw, req: (raw, req),
        flag_enabled=lambda _f: False,
        new_passthrough_turn_id=lambda: "",
        passthrough_window=lambda *_a: None,
        _HandlerSink=_FakeSink,
        get_registry=lambda: _FakeRegistry(),
        _log=lambda *_a, **_kw: None,
        _upstream_trace_headers=lambda _t: {},
        _passthrough_discard_reason=lambda *_a: "",
        REQUEST_ATTRIBUTION_ENABLED=False,
        _telemetry_record=lambda *_a, **_kw: None,
    )
    call = PassthroughCall(
        adapter=_FakeAdapter(),
        raw=b"{}",
        request={"model": "gemini-4-carbon", "reasoning_effort": "high", "messages": []},
        model_id="gemini-4-carbon",
        effort_clamp=("xhigh", "high"),
    )
    serve_passthrough(handler, host, call)
    hdr_map = dict(captured_headers)
    assert hdr_map["X-Effort-Requested"] == "xhigh"
    assert hdr_map["X-Effort-Effective"] == "high"
    assert hdr_map["X-Effort-Degraded"] == "true"
    # F-015: CR/LF и не-ASCII значения не попадают в заголовки ответа
    captured_headers.clear()
    bad_call = PassthroughCall(
        adapter=_FakeAdapter(),
        raw=b"{}",
        request={"model": "gemini-4-carbon", "reasoning_effort": "high", "messages": []},
        model_id="gemini-4-carbon",
        effort_clamp=("xhigh\r\nX-Injected: 1", "high"),
    )
    serve_passthrough(handler, host, bad_call)
    bad_hdrs = dict(captured_headers)
    assert "X-Effort-Requested" not in bad_hdrs
    assert "X-Effort-Degraded" not in bad_hdrs


@pytest.mark.parametrize("mode", ["agent", "emulate"])
@pytest.mark.parametrize("prepare", [False, True])
def test_boundary_lossless_rejection_without_admission(monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, mode: str, prepare: bool) -> None:
    from agy_runtime import lossless_prompt_facade as facade
    limits = LosslessLimits(safe_frame_bytes=90112, max_chunks=16)
    guard = ProcessAdmissionGuard.from_limits(limits)
    monkeypatch.setattr(guard, "acquire", lambda **_: pytest.fail("rejection must precede admission"))
    monkeypatch.setattr(facade, "read_agy_lossless_limits", lambda _path: limits)
    monkeypatch.setattr(facade, "get_admission_guard", lambda *_args: guard)
    monkeypatch.setenv(FLAG_CHUNK_FRAMING, "true")
    prompt = "x" * 1_440_000
    run = SimpleNamespace(mode=mode)
    options = dict(head_pruning_enabled=False, ensure_fit_fn=lambda text: text,
                   ndjson_user_line_fn=lambda text: text, config_path=tmp_path)
    with pytest.raises(facade.LosslessRejectionError, match="chunk_limit_exceeded") as caught:
        if prepare:
            facade.prepare_run_lossless_state(run, prompt, **options)
        else:
            facade.build_run_stdin_line(prompt, tool_emulation=(mode == "emulate"), **options)
    assert caught.value.http_status == 413
    receipt = caught.value.receipt.to_wire_dict()
    assert (receipt["schema"], receipt["chunk_count"], receipt["truncated"]) == ("x_bridge_loss/v2", 17, False)
    assert guard.snapshot().active == 0
    assert not getattr(run, "_lossless_slot_held", False)
