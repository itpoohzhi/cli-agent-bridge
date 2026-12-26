"""L1/L2: kill-switches guard-флагов AGY, матрица 2^4, изоляция hub и hot-reload."""

from __future__ import annotations

import builtins
import importlib.util
import itertools
import json
import os
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from adapters.agy_resume_decision_log import build_echo_policy
from core.agy_flag_config import AgyTurnConfigSnapshot
from core.agy_resume_plan import TurnShape, build_echo, make_checkpoint, select_delta
from core.tool_post_call_policy import EchoPolicyMode, PostCallState
from core.tool_post_call_tail import budgeted_close_prefix

_SRV_PATH = Path(__file__).resolve().parents[1] / "bridges/agy-bridge/server.py"
_AGY_ENV, _HUB_ENV, _TTL_ENV = "AGY_BRIDGE_DYNAMIC_CONFIG_PATH", "BRIDGE_DYNAMIC_CONFIG_PATH", "AGY_FLAG_CACHE_TTL_S"
_FIELDS: dict[str, str] = {
    "BRIDGE_TOOL_JSON_REPAIR_ENABLED": "repair_enabled", "BRIDGE_POST_CALL_CUTOFF_ENABLED": "post_call_cutoff_enabled",
    "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED": "cap_cutoff_enabled", "BRIDGE_AGY_POST_CALL_TAIL_SCAN_ENABLED": "tail_scan_enabled",
    "BRIDGE_AGY_ECHO_DEDUP_MODE": "echo_dedup_mode", "BRIDGE_AGY_EXACT_TOOL_RESULT_MODE": "exact_tool_result_mode",
    "BRIDGE_AGY_ENVELOPE_NORMALIZATION_ENABLED": "envelope_hoist_enabled",
    "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED": "envelope_conflict_guard_enabled",
}
_POLICY_MAP = {
    "BRIDGE_TOOL_JSON_REPAIR_ENABLED": "json_repair_enabled", "BRIDGE_POST_CALL_CUTOFF_ENABLED": "cutoff_enabled",
    "BRIDGE_AGY_POST_CALL_TAIL_SCAN_ENABLED": "tail_scan_enabled", "BRIDGE_AGY_ENVELOPE_NORMALIZATION_ENABLED": "envelope_normalization_enabled",
    "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED": "envelope_conflict_guard_enabled",
}
_ALL_OFF: dict[str, object] = {k: "off" if k.endswith("_MODE") else False for k in _FIELDS}
_SAFE: dict[str, object] = {**_ALL_OFF, "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED": True}
_ALL_ON: dict[str, object] = {k: "active" if k.endswith("_MODE") else True for k in _FIELDS}
_ALL_ENV = (*_FIELDS, _AGY_ENV, _HUB_ENV, _TTL_ENV)
_TOOLS = [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {a: {"type": "string"}}, "required": [a], "additionalProperties": False}}} for n, a in (("read", "path"), ("bash", "cmd"))]
_READ_CALL = '<tool_call>{"name":"read","arguments":{"path":"a.txt"}}</tool_call>'
_HOIST_CALL = '<tool_call>{"arguments":{"name":"read","path":"a.txt"}}</tool_call>'
_CONFLICT_CALL = '<tool_call>{"name":"read","arguments":{"name":"bash","path":"a.txt"}}</tool_call>'
_TAIL_CALL = _READ_CALL + "</tool_call>" + _READ_CALL


def _srv() -> Any:
    name = "agy_bridge_server_kill_switches_test"
    if name not in sys.modules:
        os.environ.setdefault("AGY_BRIDGE_KEY", "test-key-kill-switches")
        spec = importlib.util.spec_from_file_location(name, _SRV_PATH)
        assert spec and spec.loader
        mod = sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return sys.modules[name]


def _write(path: Path, payload: object) -> Path:
    tmp = path.with_suffix(".tmp")
    _ = tmp.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)
    return path


def _configure(tmp_path: Path, agy: object | None, hub: object | None = _ALL_ON, *, ttl: str | None = None) -> tuple[Any, Path]:
    srv = _srv()
    for key in _ALL_ENV:
        os.environ.pop(key, None)
    agy_path = tmp_path / "agy.json"
    if agy is not None:
        os.environ[_AGY_ENV] = str(_write(agy_path, agy))
    if hub is not None:
        os.environ[_HUB_ENV] = str(_write(tmp_path / "hub.json", hub))
    if ttl is not None:
        os.environ[_TTL_ENV] = ttl
    srv._GUARD_FLAGS_STORE.refresh()
    return srv, agy_path


def _turn(srv: Any) -> tuple[Any, list[dict[str, object]]]:
    calls: list[dict[str, object]] = []
    return srv._ToolTurn(_TOOLS, lambda _t: True, lambda _t: True, lambda b: calls.extend(b) or True), calls


def _feed(turn: Any, text: str) -> None:
    _ = turn.feed(text)
    turn.finish()


def _echo_case() -> tuple[str, str, Any, str, str]:
    prompt = "[user]\nhi\n"
    tc1 = {"id": "tc-1", "function": {"name": "read", "arguments": '{"path":"a.txt"}'}}
    fp = f"fp-{hash(TurnShape('m', 'h', 'c', True, ()))}"
    cp = make_checkpoint(prompt, fp, build_echo("ok", tool_calls=(tc1, {**tc1, "id": "tc-2"})))
    c1 = '<tool_call>{"id":"tc-1","name":"read","arguments":{"path":"a.txt"}}</tool_call>'
    dedup_tail = f"[assistant]\nok\n{c1}\n\n[tool result tc-1]\ndata\n"
    exact_tail = dedup_tail.replace(c1, c1 + c1.replace("tc-1", "tc-2"))
    return prompt, fp, cp, dedup_tail, exact_tail


@pytest.fixture(autouse=True)
def _restore_store_env() -> Iterator[None]:
    srv, saved = _srv(), {key: os.environ.get(key) for key in _ALL_ENV}
    try:
        yield
    finally:
        srv._GUARD_FLAGS_STORE.stop()
        for key, value in saved.items():
            os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
        srv._GUARD_FLAGS_STORE.refresh()


@pytest.mark.parametrize(("tail", "hoist", "guard", "dedup"), list(itertools.product([False, True], [False, True], [False, True], ["off", "active"])))
def test_matrix_16_independent_flag_masks(tmp_path: Path, tail: bool, hoist: bool, guard: bool, dedup: str) -> None:
    cfg = {**_ALL_OFF, "BRIDGE_POST_CALL_CUTOFF_ENABLED": True, "BRIDGE_AGY_POST_CALL_TAIL_SCAN_ENABLED": tail,
           "BRIDGE_AGY_ENVELOPE_NORMALIZATION_ENABLED": hoist, "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED": guard,
           "BRIDGE_AGY_ECHO_DEDUP_MODE": dedup}
    hub = {k: ("off" if v == "active" else "active" if k.endswith("_MODE") else not v) for k, v in cfg.items()}
    srv, _ = _configure(tmp_path, cfg, hub)
    t_tail, c_tail = _turn(srv)
    pol = t_tail._normalizer._post_call_policy
    assert (pol.tail_scan_enabled, pol.envelope_normalization_enabled) == (tail, hoist)
    assert (pol.envelope_conflict_guard_enabled, pol.echo_dedup_mode) == (guard, EchoPolicyMode(dedup))
    _feed(t_tail, _TAIL_CALL)
    assert (not t_tail.error and len(c_tail) == 2) if tail else bool(t_tail.error)
    t_hoist, c_hoist = _turn(srv)
    _feed(t_hoist, _HOIST_CALL)
    assert (not t_hoist.error and len(c_hoist) == 1) if hoist else bool(t_hoist.error)
    t_guard, _ = _turn(srv)
    _feed(t_guard, _CONFLICT_CALL)
    assert bool(t_guard.error) is guard


@pytest.mark.parametrize("target", list(_FIELDS))
def test_all_kill_switches_isolated_no_cross_bleed(tmp_path: Path, target: str) -> None:
    base = {**_ALL_OFF, "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED": True}
    toggled = "active" if target.endswith("_MODE") else (not bool(base[target]))
    expected = {**base, target: toggled}
    hub = {k: ("off" if v == "active" else "active" if k.endswith("_MODE") else not v) for k, v in expected.items()}
    srv, _ = _configure(tmp_path, expected, hub)
    turn, _ = _turn(srv)
    flags, pol = turn._guard_flags, turn._normalizer._post_call_policy
    assert {k: getattr(flags, attr) for k, attr in _FIELDS.items()} == expected
    assert turn._cap_cutoff_enabled is bool(expected["BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED"])
    for key, p_attr in _POLICY_MAP.items():
        assert getattr(pol, p_attr) is expected[key]
    assert pol.echo_dedup_mode is EchoPolicyMode(str(expected["BRIDGE_AGY_ECHO_DEDUP_MODE"]))


@pytest.mark.parametrize("mode", ["off", "shadow", "active"])
def test_echo_dedup_and_exact_tool_result_modes(tmp_path: Path, mode: str) -> None:
    prompt, fp, cp, dedup_tail, exact_tail = _echo_case()
    srv, _ = _configure(tmp_path, {**_ALL_OFF, "BRIDGE_AGY_ECHO_DEDUP_MODE": mode}, _ALL_ON)
    turn, _ = _turn(srv)
    pol_d = build_echo_policy(turn._guard_flags, repeatable_tool_names=("read",))
    assert turn._normalizer._post_call_policy.echo_dedup_mode is EchoPolicyMode(mode)
    assert turn._guard_flags.exact_tool_result_mode == "off"
    dec_d = select_delta(prompt + dedup_tail, fp, cp, policy=pol_d)
    assert dec_d.reason == ("resumed" if mode == "active" else "echo_mismatch")
    assert dec_d.dedup_candidate is (mode != "off")
    assert dec_d.dropped == (1 if mode != "off" else 0)
    srv, _ = _configure(tmp_path, {**_ALL_OFF, "BRIDGE_AGY_EXACT_TOOL_RESULT_MODE": mode}, _ALL_ON)
    turn2, _ = _turn(srv)
    assert turn2._guard_flags.exact_tool_result_mode == mode
    assert turn2._normalizer._post_call_policy.echo_dedup_mode is EchoPolicyMode.OFF
    dec_e = select_delta(prompt + exact_tail, fp, cp, policy=build_echo_policy(turn2._guard_flags))
    assert dec_e.reason == ("echo_mismatch" if mode == "active" else "resumed")
    assert dec_e.exact_result_mismatch is (mode != "off")


def test_hot_reload_without_restart_and_zero_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    srv, agy_path = _configure(tmp_path, _SAFE, _ALL_ON)
    t1, _ = _turn(srv)
    _ = _write(agy_path, _ALL_ON)
    srv._GUARD_FLAGS_STORE.refresh()
    with monkeypatch.context() as mp:
        for owner, name in ((builtins, "open"), (os, "open"), (os, "stat")):
            mp.setattr(owner, name, lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("I/O")))
        snap = srv._GUARD_FLAGS_STORE.current()
    assert snap.tail_scan_enabled is True and snap.exact_tool_result_mode == "active"
    t2, _ = _turn(srv)
    assert t1._guard_flags.tail_scan_enabled is False
    assert t2._guard_flags.tail_scan_enabled is True
    assert t2._normalizer._post_call_policy.echo_dedup_mode is EchoPolicyMode.ACTIVE


def test_background_store_reloads_between_turns(tmp_path: Path) -> None:
    srv, agy_path = _configure(tmp_path, _SAFE, _ALL_ON, ttl="0.01")
    srv._GUARD_FLAGS_STORE.start()
    try:
        t1, _ = _turn(srv)
        assert t1._guard_flags.envelope_hoist_enabled is False
        start = time.perf_counter()
        _ = _write(agy_path, _ALL_ON)
        deadline = time.monotonic() + 2.0
        pause = threading.Event()
        while time.monotonic() < deadline and not srv._GUARD_FLAGS_STORE.current().envelope_hoist_enabled:
            _ = pause.wait(0.005)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        t2, _ = _turn(srv)
        assert t2._guard_flags.envelope_hoist_enabled is True
        assert t2._guard_flags.exact_tool_result_mode == "active"
        assert elapsed_ms <= 1000.0
    finally:
        srv._GUARD_FLAGS_STORE.stop()


@pytest.mark.parametrize("agy", [None, {"OTHER": True}, _ALL_ON, {**_ALL_ON, "BRIDGE_AGY_ECHO_DEDUP_MODE": "strict"}, {**_ALL_ON, "BRIDGE_AGY_EXACT_TOOL_RESULT_MODE": True}])
def test_guard_snapshot_overrides_sync_flags(tmp_path: Path, agy: object | None, monkeypatch: pytest.MonkeyPatch) -> None:
    _ = _configure(tmp_path, _ALL_ON)
    srv, _ = _configure(tmp_path, agy, _ALL_ON)
    enabled = agy is _ALL_ON
    sync_cfg = AgyTurnConfigSnapshot(37, not enabled, not enabled, not enabled)
    monkeypatch.setattr(srv, "load_agy_turn_flags", lambda *_args, **_kwargs: sync_cfg)
    snapshot = srv._GUARD_FLAGS_STORE.current()
    turn, _ = _turn(srv)
    flags, pol = turn._guard_flags, turn._normalizer._post_call_policy
    assert flags is snapshot and turn._max_calls == sync_cfg.max_calls
    assert flags.corrupt is (isinstance(agy, dict) and not enabled and "OTHER" not in agy)
    expected = _ALL_ON if enabled else _SAFE
    assert {k: getattr(flags, attr) for k, attr in _FIELDS.items()} == expected
    assert turn._cap_cutoff_enabled is enabled
    for key, attr in _POLICY_MAP.items():
        assert getattr(pol, attr) is expected[key]
    assert pol.echo_dedup_mode is EchoPolicyMode(str(expected["BRIDGE_AGY_ECHO_DEDUP_MODE"]))


@pytest.mark.parametrize("layout", ["single", "split_open", "suppressed", "fits", "prose", "split_close"])
def test_post_call_tail_byte_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str) -> None:
    srv, _ = _configure(tmp_path, _ALL_ON)
    head = _READ_CALL + "ok </tool_call> "
    call = _READ_CALL.replace("a.txt", "яяяяя")
    total = len((head + call).encode("utf-8")) - 1  # Trailing space in head is suppressed.
    limit = total + (1 if layout == "fits" else -1)
    monkeypatch.setenv("AGY_MAX_TOOL_BYTES", str(limit))
    turn, published = _turn(srv)
    prose = "x" * (limit * 3)
    chunks = {"single": (head + call,), "split_open": (head + call[:6], call[6:]), "suppressed": (head, call),
              "fits": (head + call,), "prose": (head + prose, prose), "split_close": (head[:-7], head[-7:] + prose)}
    for chunk in chunks[layout]:
        _ = turn.feed(chunk)
    turn.finish()
    if layout in {"single", "split_open", "suppressed"}:
        assert "tool call buffer exceeded max bytes" in turn.error
        assert turn._limit_error.limit_kind == "bytes" and len(published) == len(turn.calls) == 1
    else:
        assert turn.ok and not turn.error and len(published) == len(turn.calls) == (2 if layout == "fits" else 1)
        assert turn._total_bytes == (total if layout == "fits" else len(head.rstrip()))


def test_orphan_think_tail_budget_and_refund(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agy_runtime.tool_turn_helpers import check_bytes_limit
    srv, _ = _configure(tmp_path, _ALL_ON)
    head = _READ_CALL + "</think>"
    limit, prose = len(head.encode("utf-8")), "x" * (len(head) * 3)
    monkeypatch.setenv("AGY_MAX_TOOL_BYTES", str(limit))
    payload, splits = head + prose, [None, *range(head.index("</tool_call>"), len(head) + 1)]
    for idx in splits:
        turn, published = _turn(srv)
        for chunk in ((payload,) if idx is None else (payload[:idx], payload[idx:])):
            _ = turn.feed(chunk)
        turn.finish()
        assert turn.ok and not turn.error and len(published) == len(turn.calls) == 1
        assert turn._total_bytes == limit
    assert budgeted_close_prefix("</thi", b"nk>x", 0, ("</think>",)) == b""
    assert budgeted_close_prefix("</thi", b"nk>x", -1, ("</think>",)) == b""
    assert budgeted_close_prefix("яя</thi", b"nk>tail", 5, ("</think>",)) == b"nk>"
    for reopen, state in ((True, PostCallState.ACTIVE), (False, PostCallState.POST_CALL_SUPPRESSED)):
        turn, _ = _turn(srv)
        turn._total_bytes, turn._normalizer._post_call_state = 5, state
        assert turn._normalizer.post_call_suppressed is (not reopen)
        assert check_bytes_limit(turn, -10, lambda _m: None, reopen=reopen) is True and turn._total_bytes == 0


def test_pre_rollback_guard_cutoff_off(tmp_path: Path) -> None:
    cfg = {**_ALL_ON, "BRIDGE_POST_CALL_CUTOFF_ENABLED": False, "BRIDGE_AGY_POST_CALL_TAIL_SCAN_ENABLED": False}
    srv, _ = _configure(tmp_path, cfg, _ALL_ON)
    turn, _ = _turn(srv)
    assert turn._normalizer._post_call_policy.cutoff_enabled is False
    _feed(turn, _TAIL_CALL)
    assert turn.error and not turn._normalizer.post_call_suppressed


def test_switch_latency_p95_within_1000ms(tmp_path: Path) -> None:
    srv, agy_path = _configure(tmp_path, _SAFE, _ALL_ON)
    samples_ms: list[float] = []
    for idx in range(20):
        want_on = bool(idx % 2)
        t0 = time.perf_counter()
        _ = _write(agy_path, _ALL_ON if want_on else _SAFE)
        srv._GUARD_FLAGS_STORE.refresh()
        turn, _ = _turn(srv)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert turn._normalizer._post_call_policy.tail_scan_enabled is want_on
    ordered = sorted(samples_ms)
    p95_ms = ordered[int(0.95 * (len(ordered) - 1))]
    assert p95_ms <= 1000.0
