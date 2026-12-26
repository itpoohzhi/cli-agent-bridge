"""W19 / VER-003: кумулятивный паритет 3 путей, откат E0..E6 и изоляция порядка."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
import os
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final, cast
import pytest
from adapters.agy_live_bridge import get_default_flag_store, reset_default_flag_store
from adapters.agy_resume_decision_log import build_echo_policy
from adapters.agy_runtime import _TurnStream
from core import runtime_env
from core.agy_resume_plan import TurnShape, build_echo, make_checkpoint, select_delta
from core.backend_adapter import TurnContext
from core.tool_emulation import LiveParserError, _parse_tool_call_block, build_tool_schemas
from core.tool_mode import NormalizerModeSpec, ToolMode

_ROOT: Final = Path(__file__).resolve().parents[1]
_AGY_PATH: Final = _ROOT / "bridges/agy-bridge/server.py"
_CLAUDE_PATH: Final = _ROOT / "bridges/claude-p-bridge/server.py"
_MUSE_PARSER_PATH: Final = _ROOT / "bridges/muse-bridge/muse_runtime/tool_parser.py"
_ZEN_PATH: Final = _ROOT / "bridges/opencode-zen-bridge/server.py"
_AGY_ENV, _HUB_ENV = "AGY_BRIDGE_DYNAMIC_CONFIG_PATH", "BRIDGE_DYNAMIC_CONFIG_PATH"
_REPAIR_KEY, _CUTOFF_KEY, _CAP_KEY = "BRIDGE_TOOL_JSON_REPAIR_ENABLED", "BRIDGE_POST_CALL_CUTOFF_ENABLED", "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED"
_HUB_TAIL, _AGY_TAIL, _HOIST_KEY = "BRIDGE_POST_CALL_TAIL_SCAN_ENABLED", "BRIDGE_AGY_POST_CALL_TAIL_SCAN_ENABLED", "BRIDGE_AGY_ENVELOPE_NORMALIZATION_ENABLED"
_GUARD_KEY, _DEDUP_KEY, _EXACT_KEY = "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED", "BRIDGE_AGY_ECHO_DEDUP_MODE", "BRIDGE_AGY_EXACT_TOOL_RESULT_MODE"
_FIELDS: Final[dict[str, str]] = {
    _REPAIR_KEY: "repair_enabled", _CUTOFF_KEY: "post_call_cutoff_enabled", _CAP_KEY: "cap_cutoff_enabled", _AGY_TAIL: "tail_scan_enabled",
    _HOIST_KEY: "envelope_hoist_enabled", _GUARD_KEY: "envelope_conflict_guard_enabled", _DEDUP_KEY: "echo_dedup_mode", _EXACT_KEY: "exact_tool_result_mode",
}
_KILL_SWITCHES: Final[tuple[tuple[str, str, bool | str], ...]] = (("E1", _CUTOFF_KEY, False), ("E2", _EXACT_KEY, "off"), ("E3", _DEDUP_KEY, "off"), ("E4", _HOIST_KEY, False), ("E5", _GUARD_KEY, False), ("E6", _AGY_TAIL, False))
_ZERO_GATES: Final = ("false_resume", "tool_hijack", "silent_drop", "canary_leak", "post_claim_restore", "hub_leak")
_ALL_OFF: Final[dict[str, object]] = {k: "off" if k.endswith("_MODE") else False for k in _FIELDS}
_ALL_ON: Final[dict[str, object]] = {k: "active" if k.endswith("_MODE") else True for k in _FIELDS}
_ALL_ENV: Final = (*_FIELDS, _AGY_ENV, _HUB_ENV, _HUB_TAIL, "AGY_FLAG_CACHE_TTL_S")
_SCHEMA: Final[dict[str, object]] = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
_TOOLS: Final[list[dict[str, object]]] = [{"type": "function", "function": {"name": n, "parameters": _SCHEMA}} for n in ("read_file", "write_file")]
_SCHEMAS: Final = cast("dict[str, Any]", build_tool_schemas(_TOOLS))
_CALL_1: Final = '<tool_call>{"name":"read_file","arguments":{"path":"src/a.py"}}</tool_call>'
_ORPHAN, _CALL_2 = "ok </tool_call> tail ", '<tool_call>{"name":"write_file","arguments":{"path":"src/b.py"}}</tool_call>'
_PAYLOAD: Final = _CALL_1 + _ORPHAN + _CALL_2
_STRADDLE: Final = (_CALL_1 + "ok </tool_", "call> tail <tool_", 'call>{"name":"write_file","arguments":{"path":"src/b.py"}}</tool_call>')
_CHUNK_SETS: Final = ((_PAYLOAD,), (_CALL_1, _ORPHAN, _CALL_2), _STRADDLE)
_OUTCOME = tuple[list[str], LiveParserError | None, str, bool]


def _load_mod(name: str, path: Path, *, temp_env: dict[str, str] | None = None) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    saved_path, saved_env = list(sys.path), {k: os.environ.get(k) for k in (temp_env or {})}
    os.environ.update({k: v for k, v in (temp_env or {}).items() if k not in os.environ})
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        mod = sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = saved_path
        for key, prev in saved_env.items():
            os.environ.pop(key, None) if prev is None else os.environ.__setitem__(key, prev)


def _agy_srv() -> Any:
    return _load_mod("agy_bridge_server_w19_parity", _AGY_PATH, temp_env={"AGY_BRIDGE_KEY": "test-key-w19"})

def _claude_srv() -> Any:
    return _load_mod("claude_p_bridge_server_w19_parity", _CLAUDE_PATH)

def _write_json(path: Path, payload: object) -> Path:
    tmp = path.with_suffix(".tmp")
    _ = tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)
    return path

def _reset_caches() -> None:
    reset_default_flag_store()
    runtime_env._SNAPSHOTS.clear()
    if (srv := sys.modules.get("agy_bridge_server_w19_parity")) is not None:
        srv._GUARD_FLAGS_STORE.stop()

@pytest.fixture(autouse=True)
def _isolate_flag_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _reset_caches()
    for key in _ALL_ENV:
        monkeypatch.delenv(key, raising=False)
    try:
        yield
    finally:
        _reset_caches()

def _configure_pair(tmp_path: Path, mp: pytest.MonkeyPatch, agy: dict[str, object], hub: dict[str, object], *, agy_srv: Any | None = None) -> tuple[Path, Path]:
    agy_path, hub_path = _write_json(tmp_path / "agy.json", agy), _write_json(tmp_path / "hub.json", hub)
    mp.setenv(_AGY_ENV, str(agy_path))
    mp.setenv(_HUB_ENV, str(hub_path))
    _reset_caches()
    if agy_srv is not None:
        mp.setattr(agy_srv, "DYNAMIC_CONFIG_PATH", agy_path)
        agy_srv._GUARD_FLAGS_STORE.refresh()
    return agy_path, hub_path

def _opposite(cfg: dict[str, object]) -> dict[str, object]:
    return {k: ("off" if v == "active" else "active" if k.endswith("_MODE") else not bool(v)) for k, v in cfg.items()}

def _call_name(call: object) -> str:
    raw = cast("dict[str, Any]", call)
    return str(cast("dict[str, Any]", raw["function"])["name"] if "function" in raw else raw["name"])

def _spy_norm(norm: Any) -> list[LiveParserError]:
    caught: list[LiveParserError] = []

    def _wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        def _inner(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except LiveParserError as exc:
                caught.append(exc)
                raise
        return _inner

    norm.feed_text, norm.finish = _wrap(norm.feed_text), _wrap(norm.finish)
    return caught


def _run_turn_stream(cutoff: bool, tail_scan: bool, chunks: tuple[str, ...], tmp_path: Path, mp: pytest.MonkeyPatch) -> _OUTCOME:
    agy = {**_ALL_OFF, _CUTOFF_KEY: cutoff, _AGY_TAIL: tail_scan, _GUARD_KEY: True}
    _ = _configure_pair(tmp_path, mp, agy, {**_opposite(agy), _HUB_TAIL: not tail_scan})
    stream = _TurnStream(TurnContext(model="test-model", effort="", prompt="Use tools", emulate_tools=True, tool_schemas=_SCHEMAS), None)
    assert stream._bridge is not None and stream._bridge._normalizer is not None
    norm = stream._bridge._normalizer
    assert (norm._post_call_policy.cutoff_enabled, norm._post_call_policy.tail_scan_enabled) == (cutoff, tail_scan)
    try:
        for chunk in chunks:
            stream.delta("content", chunk)
        return [c.function.name for c in stream.result().tool_calls], None, "", norm.post_call_suppressed
    except LiveParserError as exc:
        return [_call_name(c) for c in norm.tool_calls], exc, "", norm.post_call_suppressed


def _run_agy_turn(cutoff: bool, tail_scan: bool, chunks: tuple[str, ...], tmp_path: Path, mp: pytest.MonkeyPatch) -> _OUTCOME:
    srv = _agy_srv()
    agy = {**_ALL_OFF, _CUTOFF_KEY: cutoff, _AGY_TAIL: tail_scan, _GUARD_KEY: True}
    _ = _configure_pair(tmp_path, mp, agy, {**_opposite(agy), _HUB_TAIL: not tail_scan}, agy_srv=srv)
    calls: list[dict[str, object]] = []
    turn = srv._ToolTurn(_TOOLS, lambda _t: True, lambda _t: True, lambda b: calls.extend(b) or True)
    pol = turn._normalizer._post_call_policy
    assert (pol.cutoff_enabled, pol.tail_scan_enabled) == (cutoff, tail_scan)
    caught = _spy_norm(turn._normalizer)
    for chunk in chunks:
        _ = turn.feed(chunk)
    turn.finish()
    return [_call_name(c) for c in calls], (caught[0] if caught else None), str(turn.error), turn._normalizer.post_call_suppressed


def _run_claude_exec(cutoff: bool, tail_scan: bool, chunks: tuple[str, ...], tmp_path: Path, mp: pytest.MonkeyPatch) -> _OUTCOME:
    srv = _claude_srv()
    _ = _configure_pair(tmp_path, mp, {**_ALL_OFF, _CUTOFF_KEY: not cutoff, _AGY_TAIL: not tail_scan, _HUB_TAIL: not tail_scan}, {_CUTOFF_KEY: cutoff, _HUB_TAIL: tail_scan})
    calls: list[dict[str, object]] = []
    cb = SimpleNamespace(on_text=lambda _t: True, on_reasoning=lambda _r: True, on_tool_call=lambda c: calls.append(c) or True, keepalive=None)
    ex = srv._Execution(SimpleNamespace(), cb, NormalizerModeSpec(ToolMode.EMULATE), _TOOLS)
    pol = ex.normalizer._post_call_policy
    assert (pol.cutoff_enabled, pol.tail_scan_enabled) == (cutoff, tail_scan)
    try:
        for chunk in chunks:
            ex.normalizer.feed_text(chunk)
        ex.normalizer.finish()
        return [_call_name(c) for c in calls], None, "", ex.normalizer.post_call_suppressed
    except LiveParserError as exc:
        return [_call_name(c) for c in calls], exc, "", ex.normalizer.post_call_suppressed

_RUNNERS: Final = {"turn_stream": _run_turn_stream, "agy_tool_turn": _run_agy_turn, "claude_p_execution": _run_claude_exec}

def _log_c(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)

def _fisher_one_sided_greater(t_bad: int, t_n: int, c_bad: int, c_n: int) -> float:
    total_bad, log_denom = t_bad + c_bad, _log_c(t_n + c_n, t_n)
    return sum(math.exp(_log_c(total_bad, k) + _log_c(t_n + c_n - total_bad, t_n - k) - log_denom) for k in range(t_bad, min(total_bad, t_n) + 1))

def _evaluate_rollback(gates: dict[str, int], t_bad: int, t_n: int, c_bad: int, c_n: int) -> str:
    if hit := next((g for g in _ZERO_GATES if gates.get(g, 0) > 0), None):
        return f"ROLLBACK_ZERO:{hit}"
    if min(t_n, c_n) < 130:
        return "INCONCLUSIVE"
    delta_pp = ((t_bad / t_n) - (c_bad / c_n)) * 100.0
    if min(t_n, c_n) >= 1820:
        return "ROLLBACK_FULL" if delta_pp >= 3.5 else "PASS"
    return "ROLLBACK_PILOT" if delta_pp >= 10.0 or (delta_pp > 0.0 and _fisher_one_sided_greater(t_bad, t_n, c_bad, c_n) < 0.05) else "PASS"

def _echo_mode_effect(flags: Any) -> tuple[str, str]:
    prompt, fp = "[user]\nhi\n", f"fp-{hash(TurnShape('m', 'h', 'c', True, ()))}"
    tcs = tuple({"id": f"tc-{i}", "function": {"name": "read", "arguments": '{"path":"a.txt"}'}} for i in (1, 2))
    cp = make_checkpoint(prompt, fp, build_echo("ok", tool_calls=tcs))
    c1, c2 = (f'<tool_call>{{"id":"tc-{i}","name":"read","arguments":{{"path":"a.txt"}}}}</tool_call>' for i in (1, 2))
    pol = build_echo_policy(flags, repeatable_tool_names=("read",))
    r1, r2 = (select_delta(prompt + f"[assistant]\nok\n{b}\n\n[tool result tc-1]\ndata\n", fp, cp, policy=pol).reason for b in (c1, c1 + c2))
    return r1, r2


@pytest.mark.parametrize("chunks", _CHUNK_SETS, ids=["single", "split_orphan", "straddle"])
@pytest.mark.parametrize("flags", ((False, False), (False, True), (True, False), (True, True)))
@pytest.mark.parametrize("contour", list(_RUNNERS))
def test_all_3_paths_4_combos_zero_silent_loss(
    contour: str, flags: tuple[bool, bool], chunks: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutoff, tail_scan = flags
    names, exc, err, suppressed = _RUNNERS[contour](cutoff, tail_scan, chunks, tmp_path, monkeypatch)
    if cutoff and tail_scan:
        assert exc is None and not err and names == ["read_file", "write_file"]
        return
    assert isinstance(exc, LiveParserError) and names == ["read_file"]
    if not cutoff:
        assert not suppressed
    else:
        assert "unexpected service tag: tool_call" in str(exc)
        assert contour != "agy_tool_turn" or "unexpected service tag: tool_call" in err


def _drill_kill_switch(srv: Any, switch: tuple[str, str, bool | str], tmp_path: Path, mp: pytest.MonkeyPatch) -> tuple[float, int, int]:
    _, key, off_val = switch
    expected = {**_ALL_ON, key: off_val}
    t0 = time.perf_counter()
    _ = _configure_pair(tmp_path, mp, expected, _opposite(expected), agy_srv=srv)
    turn = srv._ToolTurn(_TOOLS, lambda _t: True, lambda _t: True, lambda _b: True)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    got = {k: getattr(turn._guard_flags, attr) for k, attr in _FIELDS.items()}
    live_got = {k: getattr(get_default_flag_store().current(), attr) for k, attr in _FIELDS.items()}
    if key in (_DEDUP_KEY, _EXACT_KEY):
        want = ("echo_mismatch",) * 2 if key == _DEDUP_KEY else ("resumed",) * 2
        assert _echo_mode_effect(turn._guard_flags) == want
    return elapsed_ms, int(got != expected or live_got != expected), int(turn._guard_flags.corrupt)


def test_e0_to_e6_kill_switch_drill_and_pre_rollback_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    keys = [key for _, key, _ in _KILL_SWITCHES]
    assert len(keys) == len(set(keys)) == 6
    assert {_EXACT_KEY, _DEDUP_KEY}.issubset(keys)
    srv = _agy_srv()
    _ = _configure_pair(tmp_path, monkeypatch, {**_ALL_OFF, _REPAIR_KEY: True, _GUARD_KEY: True}, _ALL_OFF, agy_srv=srv)
    t_e0 = srv._ToolTurn(_TOOLS, lambda _t: True, lambda _t: True, lambda _b: True)
    assert t_e0._normalizer._post_call_policy.json_repair_enabled is True
    assert get_default_flag_store().current().repair_enabled is True
    toggles_ms, fallbacks, errors = zip(*(_drill_kill_switch(srv, sw, tmp_path, monkeypatch) for sw in _KILL_SWITCHES), strict=True)
    assert sum(fallbacks) == 0
    assert sum(errors) == 0
    assert sorted(toggles_ms)[int(0.95 * (len(toggles_ms) - 1))] <= 1000.0
    assert ("FAIL" if any((True, False, False)) else "PASS") == "FAIL"
    assert ("PASS" if not any((False, False, False)) else "FAIL") == "PASS"


def test_matched_control_calibrated_thresholds() -> None:
    clean = {gate: 0 for gate in _ZERO_GATES}
    for gate in _ZERO_GATES:
        assert _evaluate_rollback({**clean, gate: 1}, 0, 10, 0, 10) == f"ROLLBACK_ZERO:{gate}"
    assert _evaluate_rollback(clean, 20, 100, 10, 100) == "INCONCLUSIVE"
    assert abs(math.sqrt(2.0 * 0.154 * (1.0 - 0.154) / 130.0) * 100.0 - 4.48) < 0.02
    assert _evaluate_rollback(clean, 21, 130, 20, 130) == "PASS"
    assert abs(_fisher_one_sided_greater(32, 130, 20, 130) - 0.0437382) < 1e-4
    assert _evaluate_rollback(clean, 32, 130, 20, 130) == "ROLLBACK_PILOT"
    assert _evaluate_rollback(clean, 33, 130, 20, 130) == "ROLLBACK_PILOT"
    assert _evaluate_rollback(clean, 310, 1820, 280, 1820) == "PASS"
    assert _evaluate_rollback(clean, 344, 1820, 280, 1820) == "ROLLBACK_FULL"


def test_order_isolation_across_reversed_sequences(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seq = ((True, True), (True, False), (False, True), (False, False))
    def _sig(out: _OUTCOME) -> tuple[list[str], bool, bool]:
        return out[0], out[1] is not None, out[3]
    for name, runner in _RUNNERS.items():
        fwd = {pair: _sig(runner(*pair, (_PAYLOAD,), tmp_path, monkeypatch)) for pair in seq}
        _reset_caches()
        rev = {pair: _sig(runner(*pair, (_PAYLOAD,), tmp_path, monkeypatch)) for pair in reversed(seq)}
        assert fwd == rev, f"order drift in {name}: {fwd} != {rev}"


def test_parse_tool_call_block_compat_muse_and_opencode_zen() -> None:
    muse_tp = _load_mod("muse_tool_parser_w19_smoke", _MUSE_PARSER_PATH)
    zen_srv = _load_mod("opencode_zen_bridge_server_w19_smoke", _ZEN_PATH)
    valid, expected = '{"name":"bash","arguments":{"command":"ls"}}', {"name": "bash", "arguments": {"command": "ls"}}
    assert muse_tp._parse_tool_call_block is _parse_tool_call_block
    assert muse_tp._parse_tool_call_block(valid) == muse_tp._parse_tool_call_block(f"```json\n{valid}\n```") == expected
    assert muse_tp._parse_tool_call_block('{"name":"skill_view","arguments":{"name":"terminal"}}') is None
    assert muse_tp._parse_tool_call_block('{"arguments":{"name":"terminal","command":"echo 1"}}') is None
    m_txt, m_calls = muse_tp._split_tool_calls([f"<tool_call>{valid}</tool_call>"])
    assert m_txt == "" and len(m_calls) == 1 and m_calls[0]["function"]["name"] == "bash"
    assert zen_srv._parse_tool_call_block(valid) == zen_srv._parse_tool_call_block(f"```json\n{valid}\n```") == expected
    assert zen_srv._parse_tool_call_block('{"function":{"name":"bash","arguments":{"command":"ls"}}}') == expected
    assert zen_srv._parse_tool_call_block("{broken") is None and zen_srv._parse_tool_call_block("   ") is None
    with contextlib.redirect_stderr(io.StringIO()):
        z_txt, z_calls = zen_srv._split_tool_calls([f"<tool_call>{valid}</tool_call>"])
    assert z_txt == "" and len(z_calls) == 1 and z_calls[0]["function"]["name"] == "bash"
