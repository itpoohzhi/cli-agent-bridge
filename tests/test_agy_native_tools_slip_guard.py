"""P3-W2: интеграция guard срыва на нативные инструменты в `_run_once_impl()` agy-bridge."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from resilience_wiring_support import load_server

from core.agy_native_tools_slip_policy import (
    FLAG_AGY_NATIVE_TOOLS_SLIP_GUARD as FLAG,
    is_native_tools_slip_guard_enabled,
)

from core.prompt_budget_policy import LazyPromptMaterializer

MARKER = "[DSH_NATIVE_TOOLS_PROHIBITION]"
DENIED_PERMISSION = 'Jetski: no output produced. required the "command" permission, so it was auto-denied'
OLD_CID = "11111111-2222-3333-4444-555555555555"
Out = dict[str, object]


def _noop(*_a: object, **_k: object) -> None:
    return None


def _out(**kw: object) -> Out:
    base: Out = {"state": "done", "rc": 0, "text": "", "tool_calls": [], "tool_events": 2, "err": ""}
    return {**base, **kw}


def _ok() -> Out:
    return _out(text="ответ", rc=0, tool_events=0)


def _cfg(tmp_path: Path, value: object = True) -> Path:
    path = tmp_path / "dynamic_config.json"
    _ = path.write_text(json.dumps({FLAG: value}), encoding="utf-8")
    return path


class _Stub(SimpleNamespace):
    """Заглушка зависимостей сервера: неизвестные методы — no-op."""

    def __getattr__(self, _name: str) -> Callable[..., None]:
        return _noop


class _Rig:
    """Записывающий стенд: запуски, промпты, логи и сброс cid."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.logs: list[str] = []
        self.released: list[str] = []
        self.invalidated: list[str] = []
        self.ctx: dict[str, object] = {}
        self.runs = 0


def _rig(  # noqa: PLR0913
    mp: pytest.MonkeyPatch, cfg: Path, outs: list[Out], errs: list[list[str]] | None = None,
    tails: list[str] | None = None,
) -> tuple[Callable[[dict[str, object]], Out], _Rig]:
    srv = load_server()
    rig = _Rig()
    mp.delenv(FLAG, raising=False)
    mp.setattr(srv, "DYNAMIC_CONFIG_PATH", cfg)
    stub = _Stub
    mp.setattr(srv, "_hygiene_rt", lambda: stub(acquire=lambda *a, **k: stub(admitted=True, ticket_id="t")))
    mp.setattr(srv, "_TURN_RESILIENCE", stub(take=lambda *a, **k: False, delivered_after_commit=lambda c, o, d: d))
    mp.setattr(srv, "_lsc", stub(usage_drain_settings=lambda **k: (False, 0.0), classify_cloud_mode=lambda e: "t"))
    mp.setattr(srv, "_u_fin", stub(ensure_drained_before_usage=_noop))
    mp.setattr(srv, "_p12_seam", lambda: stub(release_slots_and_admission=_noop))
    for name, val in {
        "_launcher": _noop, "_retry_credit": _noop, "_retry_take": lambda: False,
        "_retry_pause_s": lambda a: 0.0, "_incident_retry_allowed": lambda *a: False,
        "_is_cli_rejection_outcome": lambda o: False, "_build_timeout_policy": _noop,
        "should_allow_retry_attempt": lambda **k: (True, ""), "capture_run_identity": _noop,
        "resolve_run_chat_key": lambda c: "", "_log": rig.logs.append,
        "calculate_retry_budget": lambda *a, **k: stub(allow_retry=True, attempt_s=0.0),
        "_cid_release": lambda cid, turn: rig.released.append(cid),
        "_session_invalidate": lambda key, cid: rig.invalidated.append(cid),
    }.items():
        mp.setattr(srv, name, val)

    def _make_run(prompt: str, *_a: object, **_k: object) -> SimpleNamespace:
        idx = rig.runs
        rig.runs += 1
        rig.prompts.append(prompt)
        run = SimpleNamespace(err_box=list(errs[idx]) if errs and idx < len(errs) else [],
                   _persistent_mode=False, proc=stub(pid=0, poll=lambda: None), close=_noop)
        if tails is not None:
            handle = stub(stderr_tail=lambda: tails[min(idx, len(tails) - 1)])
            run._persistent_lease = stub(handle=handle)  # pyright: ignore[reportPrivateUsage]
        return run

    mp.setattr(srv, "Run", _make_run)
    cls = next(v for v in vars(srv).values() if isinstance(v, type) and "_run_once_impl" in v.__dict__)
    handler = object.__new__(type("_Handler", (cls,), {"__getattr__": lambda s, n: _noop}))
    setattr(handler, "_registry_job", None)
    setattr(handler, "_acquire_slot", lambda keepalive: "")
    seq = iter(outs)
    setattr(handler, "_execute", lambda run, *a, **k: dict(next(seq)))

    def _call(ctx: dict[str, object]) -> Out:
        full = {"model": "m", "effort": "off", "tag": "t", "model_len": 1, "effort_source": "t", "cwd": "/tmp",
                "tools_count": 3, "emulate_tools": True, "stream_resilience_enabled": False,
                "prompt": "задача", "full_prompt": "задача", **ctx}
        rig.ctx = full
        return cast(Callable[..., Out], getattr(handler, "_run_once_impl"))(full, _noop, _noop, _noop, _noop)

    return _call, rig


def test_flag_off_keeps_legacy_behaviour(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path, False), [_out(err=DENIED_PERMISSION)])
    out = call({})
    assert (out["state"], out["text"], out["tool_events"]) == ("done", "", 2)
    assert rig.runs == 1 and rig.prompts == ["задача"] and not rig.released
    assert not any("native_tools_slip" in line for line in rig.logs)


def test_evd_m01_auto_denied_retries_with_fresh_cid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(), _ok()], errs=[[DENIED_PERMISSION]])
    out = call({"conversation_id": OLD_CID, "hot_resumed": True, "sess_key": ("k",), "turn_id": "turn-1"})
    assert out["state"] == "done" and out["text"] == "ответ" and rig.runs == 2
    assert MARKER in rig.prompts[0] and "[DSH_SLIP_RECOVERY" in rig.prompts[1]
    assert "<tool_call>" in rig.prompts[0] and "\\<tool_call>" not in rig.prompts[0]
    assert rig.released == [OLD_CID] and rig.invalidated == [OLD_CID]
    assert any("native_tools_slip_detected reason=auto_denied_permission" in line for line in rig.logs)


def test_evd_m01_retry_exhausted_is_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    errs = [[DENIED_PERMISSION], [DENIED_PERMISSION]]
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(), _out()], errs=errs)
    out = call({"conversation_id": OLD_CID, "hot_resumed": True, "turn_id": "turn-1"})
    assert rig.runs == 2
    assert (out["state"], out["rc"]) == ("agy_error", 1)
    assert "(HTTP 502)" in str(out["err"]) and out["native_tools_slip"] == "auto_denied_permission"
    assert "native_tools_slip_auto_denied" in str(out["err"])
    assert [cid for cid in rig.released if cid] == [OLD_CID]  # повторный сброс уже пустого cid — no-op


def test_evd_m02_events_without_output_retry_then_recover(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(tool_events=9), _ok()])
    out = call({"tools_count": 42, "conversation_id": OLD_CID, "turn_id": "turn-1"})
    assert out["text"] == "ответ" and rig.runs == 2
    assert any("reason=native_tool_events_empty_output action=retry_fresh_cid" in ln for ln in rig.logs)
    assert rig.released == [OLD_CID]


def test_evd_m02_post_commit_never_replays_turn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(tool_events=9), _ok()])
    out = call({"tools_count": 42, "stream_committed": True, "conversation_id": OLD_CID, "turn_id": "turn-1"})
    assert rig.runs == 1 and out["state"] == "agy_error" and "(HTTP 502)" in str(out["err"])
    assert out["rc"] == 1 and rig.released == [OLD_CID]
    body = load_server().Handler._error_body(out, resilience=True)  # pyright: ignore[reportAny]
    assert body["code"] == 502 and out["tool_events"] == 0 and out["native_tools_slip_tool_events"] == 9
    assert "native_tools_slip_native_tool_events_empty_output" in str(out["err"])
    assert any("action=fail_closed_error" in line and "stream_committed=True" in line for line in rig.logs)


def test_image_fallback_view_file_is_not_a_slip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(tool_events=1)])
    out = call({"has_attachments": True, "cwd": "workspace-read"})
    assert (out["state"], out["text"]) == ("done", "") and rig.runs == 1 and not rig.released
    assert not any("native_tools_slip_detected" in line for line in rig.logs)


def test_image_fallback_auto_denied_keeps_view_file_carveout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(tool_events=0), _ok()], errs=[[DENIED_PERMISSION]])
    out = call({"has_attachments": True, "cwd": "workspace-read", "conversation_id": OLD_CID, "turn_id": "x"})
    assert out["text"] == "ответ" and rig.runs == 2
    carve = "Native view_file is allowed ONLY for files listed in [attachments]."
    assert carve in rig.prompts[0] and carve in rig.prompts[1]
    assert "[DSH_SLIP_RECOVERY" in rig.prompts[1]


def test_attachment_with_native_run_command_is_slip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    outs = [_out(tool_events=1, tool_event_names=("run_command",)), _ok()]
    call, rig = _rig(monkeypatch, _cfg(tmp_path), outs)
    assert call({"has_attachments": True, "turn_id": "t"})["text"] == "ответ" and rig.runs == 2


def test_capacity_exhausted_is_not_a_slip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(state="capacity_exhausted", tool_events=2)])
    out = call({})
    assert out["state"] == "capacity_exhausted" and rig.runs == 1 and not rig.released


def test_zero_canon_judge_is_untouched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    denied = _out(tool_events=0, err=DENIED_PERMISSION)
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [denied, _ok()], errs=[[DENIED_PERMISSION]])
    out = call({"zero_canon": True, "tools_count": 0, "prompt": "судья", "full_prompt": "судья"})
    assert rig.prompts == ["судья"] and MARKER not in rig.prompts[0]
    assert rig.prompts[0].encode() == "судья".encode()
    assert rig.runs == 1 and out["state"] == "done" and out["text"] == ""
    assert not any("native_tools_slip_detected" in line for line in rig.logs)


def test_persistent_worker_stderr_tail_is_detected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(), _ok()], tails=[DENIED_PERMISSION, ""])
    out = call({"conversation_id": OLD_CID, "turn_id": "turn-1"})
    assert out["text"] == "ответ" and rig.runs == 2
    assert any("reason=auto_denied_permission" in line for line in rig.logs)


@pytest.mark.parametrize("kind", ["missing", "empty", "broken", "symlink", "null"])
def test_kill_switch_defaults_false_for_unsafe_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    path = tmp_path / "dynamic_config.json"
    if kind == "empty":
        _ = path.write_text("", encoding="utf-8")
    elif kind == "broken":
        _ = path.write_text("{not json", encoding="utf-8")
    elif kind == "null":
        _ = path.write_text("{}", encoding="utf-8")
    elif kind == "symlink":
        real = tmp_path / "real.json"
        _ = real.write_text(json.dumps({FLAG: True}), encoding="utf-8")
        os.symlink(real, path)
    assert is_native_tools_slip_guard_enabled(path) is False
    assert is_native_tools_slip_guard_enabled(None) is False


def test_kill_switch_toggles_restartless(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    path = _cfg(tmp_path, False)
    states: list[bool] = []
    for value in (False, True, False):
        _ = path.write_text(json.dumps({FLAG: value}), encoding="utf-8")
        states.append(is_native_tools_slip_guard_enabled(path))
    assert states == [False, True, False]
    call, rig = _rig(monkeypatch, path, [_out(err=DENIED_PERMISSION)])
    assert call({})["text"] == "" and rig.runs == 1
    _ = path.write_text(json.dumps({FLAG: True}), encoding="utf-8")
    call2, rig2 = _rig(monkeypatch, path, [_out(), _ok()], errs=[[DENIED_PERMISSION]])
    assert call2({"turn_id": "t"})["text"] == "ответ" and rig2.runs == 2


@pytest.mark.parametrize("slip", [False, True])
def test_lazy_full_prompt_materializes_only_for_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, slip: bool,
) -> None:
    calls = 0

    def build() -> str:
        nonlocal calls
        calls += 1
        return "полный материализованный контекст"

    lazy = LazyPromptMaterializer(build)
    outs = [_out(err=DENIED_PERMISSION), _ok()] if slip else [_ok()]
    call, rig = _rig(monkeypatch, _cfg(tmp_path), outs)
    assert call({"full_prompt": lazy, "hot_resumed": True})["state"] == "done"
    assert calls == int(slip) and rig.runs == 1 + int(slip)
    if slip:
        assert "полный материализованный контекст" in rig.prompts[1]
        assert "LazyPromptMaterializer" not in rig.prompts[1]
        assert MARKER in rig.prompts[1]
        assert rig.ctx["prompt"] == rig.ctx["full_prompt"] and "[DSH_SLIP_RECOVERY" in str(rig.ctx["prompt"])
    else:
        assert isinstance(rig.ctx["full_prompt"], LazyPromptMaterializer)
        assert rig.ctx["full_prompt"] is lazy


def test_production_image_attachments_allow_native_view(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(tool_events=1)])
    srv = load_server()
    monkeypatch.setattr(srv, "_image_gate", lambda *a: None)
    monkeypatch.setattr(srv, "_stage_images", _noop)
    monkeypatch.setattr(srv, "_release_img_dir", _noop)
    out = call({"images": [{"path": tmp_path / "img-1.png"}], "img_dir": tmp_path / "imgs"})
    assert rig.runs == 1 and out["state"] == "done" and not rig.released
    assert "Native view_file is allowed ONLY for files listed in [attachments]." in rig.prompts[0]


@pytest.mark.parametrize("resilience", [False, True])
def test_live_sse_commit_fails_closed_without_explicit_ctx_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, resilience: bool,
) -> None:
    call, rig = _rig(monkeypatch, _cfg(tmp_path), [_out(reasoning="размышляю...", tool_events=3)])
    if resilience:
        monkeypatch.setattr(load_server(), "_TURN_RESILIENCE", _Stub(delivered_after_commit=lambda *a: True))
    out = call({"stream": not resilience, "stream_resilience_enabled": resilience,
                "conversation_id": OLD_CID, "sess_key": ("k",), "turn_id": "t"})
    assert "stream_committed" not in rig.ctx
    assert out["state"] == "agy_error" and "(HTTP 502)" in str(out["err"]) and rig.runs == 1
    assert rig.released == rig.invalidated == [OLD_CID]
    assert rig.ctx["conversation_id"] == "" and rig.ctx["hot_resumed"] is False
