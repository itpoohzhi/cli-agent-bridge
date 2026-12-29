"""Direct regression tests for the council R1 fixes."""
from __future__ import annotations

import ast
import contextlib
import threading
from pathlib import Path
from types import SimpleNamespace

from core.bridge_native_event_audit import NativeAuditInput, audit_native_events
from core.turn_outcome_contract import format_dispatch_done_suffix

REPO_ROOT = Path(__file__).resolve().parents[2]
SLIP_REASON = "native_text_plus_write: native tool slip detected"


class _SpawnBlocked(RuntimeError):
    """Raised instead of starting a real process."""


class _FakeStandby:
    def __init__(self) -> None:
        self.released: list[tuple[str, bool]] = []

    def claim(self, *_args, **_kwargs):
        return SimpleNamespace(slot_id="slot-bad")

    def submit_demand(self, *_args, **_kwargs) -> None:
        return None

    def release_claimed(self, slot_id, *, success=True) -> None:
        self.released.append((slot_id, success))


class _FakeAdmission:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.released: list[str] = []

    def release(self, reservation_id, **_kwargs) -> None:
        self.released.append(reservation_id)
        if self.error is not None:
            raise self.error


def _affinity_key():
    from core.agy_resident_home import ResidentAffinityKey

    return ResidentAffinityKey(
        owner_hash="owner", subagent_id="session", model="gemini-helium",
        effort="high", profile_tag="standard",
    )


def _captured_on_complete(monkeypatch, tmp_path, standby, admission):
    """Run _finish_teardown with a fake reaper and return target.on_complete."""
    from adapters.stdio_drivers import agy_stream_driver as mod
    from core.agy_resident_home import ResidentHomeStore

    captured = []

    def fake_reap(target, **_kwargs):
        captured.append(target.on_complete)
        return SimpleNamespace(emit_lock_acquired=True, can_remove_home=True)

    monkeypatch.setattr(mod, "reap_slot", fake_reap)
    home = tmp_path / "slot-home"
    home.mkdir()
    slot = mod._Slot(
        key=_affinity_key(), generation=1, epoch=1, state="retired",
        transport=SimpleNamespace(pgid=123, terminate_group=lambda timeout_s=2.0: True),
        home_dir=home, reasoning_state=mod.SlotReasoningState(home_dir=home),
        created_at=0.0, last_used_at=0.0, spawn_print_timeout_s=30,
        teardown_started=True, reap_released=False,
        admission_reservation_id="res-1", standby_slot_id="slot-9", retired=True,
    )
    pool = mod.ResidentAgyPool.__new__(mod.ResidentAgyPool)
    pool._lock = threading.RLock()
    pool._reap_cond = threading.Condition(pool._lock)
    pool._reaping_count = 1
    pool._policy = mod.PoolPolicy()
    pool._slots = {}
    pool._admission = admission
    pool._standby_runtime = standby
    pool._home_store = ResidentHomeStore(tmp_path / "homes")
    pool._finish_teardown(slot)
    assert len(captured) == 1
    return captured[0]


def test_dispatch_done_suffix_returns_str_without_mutating_input():
    out = {"state": "ok", "rc": 0, "text": "hello"}
    before = dict(out)
    for observe in (False, True):
        suffix = format_dispatch_done_suffix(out, request_id="req-1", observe_enabled=observe)
        assert isinstance(suffix, str)
    assert out == before


def test_probe2_write_file_with_text_is_slip():
    verdict = audit_native_events(
        NativeAuditInput(
            emulate_tools=True, text="Запись удалась", tool_events=1,
            native_tool_names=("write_file",), request_id="probe2",
        ),
        strict_enabled=True,
    )
    assert verdict.slipped is True
    assert verdict.event_class == "text_plus_write"


def test_plain_text_without_native_events_is_not_slip():
    verdict = audit_native_events(
        NativeAuditInput(emulate_tools=True, text="hello"), strict_enabled=True
    )
    assert verdict.slipped is False


def test_bad_standby_claim_is_released_as_failure(tmp_path):
    from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver, load_agy_resident_config
    from adapters.stdio_drivers.agy_slot_factory import (
        SlotCreateRequest, SlotFactoryDeps, create_agy_slot,
    )
    from core.agy_turn_policy import AgyTurnPolicy, ResidentAccelPolicy
    from core.backend_adapter import TurnContext

    def blocked_transport(*_args, **_kwargs):
        raise _SpawnBlocked("cold spawn is disabled in unit tests")

    source_home = tmp_path / "source"
    source_home.mkdir()
    standby = _FakeStandby()
    slot_dir = tmp_path / "slot"
    slot_dir.mkdir()
    deps = SlotFactoryDeps(
        home_store=SimpleNamespace(prepare_slot_home=lambda *_a: slot_dir, remove_slot_home=lambda *_a: None),
        driver=AgyStreamJsonDriver(load_agy_resident_config({})),
        base_env={"HOME": str(source_home)}, source_home=source_home,
        transport_factory=blocked_transport, clock=lambda: 100.0,
        standby_runtime=standby,
    )
    req = SlotCreateRequest(
        key=_affinity_key(),
        ctx=TurnContext(model="gemini-helium", prompt="hi", effort="high", cwd="/tmp"),
        gen=1, fingerprint="fp-1", required_s=30,
        turn_policy=AgyTurnPolicy(accel=ResidentAccelPolicy(demand_standby_enabled=True)),
        total_mem_mb=65536, free_mem_pct=80.0, observed_rss_mb=0,
    )
    # The cold fallback may hit the blocked factory; the bad claim must be released anyway.
    with contextlib.suppress(_SpawnBlocked):
        create_agy_slot(deps, req)
    assert ("slot-bad", False) in standby.released
    assert ("slot-bad", True) not in standby.released


def test_admission_release_error_still_releases_standby(monkeypatch, tmp_path):
    standby = _FakeStandby()
    admission = _FakeAdmission(RuntimeError("boom"))
    on_complete = _captured_on_complete(monkeypatch, tmp_path, standby, admission)
    on_complete(True)
    assert admission.released == ["res-1"]
    assert standby.released == [("slot-9", False)]


def test_standby_released_once_and_only_after_confirmed_reap(monkeypatch, tmp_path):
    standby = _FakeStandby()
    on_complete = _captured_on_complete(monkeypatch, tmp_path, standby, _FakeAdmission())
    on_complete(False)
    assert standby.released == []
    on_complete(True)
    assert standby.released == [("slot-9", False)]
    on_complete(True)
    assert standby.released == [("slot-9", False)]


def _execute_adapter_turn(monkeypatch, tmp_path, slip_reason):
    from adapters import agy_adapter
    from core.backend_adapter import TurnContext, TurnResult, Usage

    class FakeRuntime:
        state = SimpleNamespace(namespace_dir=tmp_path, admission=SimpleNamespace(draining=False), sessions=SimpleNamespace(sessions={}))
        config_resolver = SimpleNamespace()
        def execute_turn(self, _ctx, *_args, **_kwargs):
            usage = Usage(input_tokens=10, output_tokens=5)
            return TurnResult(state="ok", rc=0, text="hello", usage=usage)

    monkeypatch.setattr(agy_adapter, "audit_turn_native_slip", lambda *_a, **_k: slip_reason)
    adapter = agy_adapter.AgyBackendAdapter(
        env={"BRIDGE_V1_NATIVE_EVENT_AUDIT_ENABLED": "true"}, runtime=FakeRuntime()
    )
    ctx = TurnContext(
        model="gemini-helium", prompt="hi", effort="high", emulate_tools=True, cwd=str(tmp_path)
    )
    return adapter.execute_turn(ctx, None)


def test_native_slip_sets_error_and_preserves_text_and_usage(monkeypatch, tmp_path):
    result = _execute_adapter_turn(monkeypatch, tmp_path, SLIP_REASON)
    assert (result.state, result.rc, result.error_kind) == ("error", 1, "native_slip")
    assert result.text == "hello"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (10, 5)


def test_turn_dispatch_does_not_import_adapters():
    tree = ast.parse((REPO_ROOT / "core" / "turn_dispatch.py").read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
    assert [name for name in imported if name.startswith("adapters")] == []
