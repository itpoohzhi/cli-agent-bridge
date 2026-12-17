"""L1/L2: graceful cap-cutoff, config-split AGY/hub, cap-parity и kill-switch."""

from __future__ import annotations

import importlib.util
import json
import os
import random
import sys
from pathlib import Path
from typing import Any

import pytest

from adapters.passthrough_adapter import PassthroughLimits
from core import recovery_flags as rf, stream_resilience_runtime as srr
from core import tool_call_cap_policy as cp
from core.agy_dynamic_config_path import AGY_DYNAMIC_CONFIG_ENV as AGY_CFG_ENV
from core.log_redaction import redact_log_text
from core.tool_call_schema_policy import ToolCallLimitExceededError as LimitErr
from core.tool_emulation import ToolCallParser
from core.tool_turn_settle_policy import decide_session_commit

MP, P, _PT = pytest.MonkeyPatch, pytest.mark.parametrize, PassthroughLimits.from_env
_SRV_PATH = Path(__file__).resolve().parents[1] / "bridges/agy-bridge/server.py"
_CAP_ENV, _HUB_ENV = rf.TOOL_CALL_CAP_CUTOFF_FLAG_ENV, rf.CONFIG_PATH_ENV
_REP_ENV, _ERR_T = rf.TOOL_JSON_REPAIR_FLAG_ENV, "tool_call_limit_exceeded"
_F_REP, _F_CAP = rf.read_tool_json_repair_enabled, rf.read_tool_call_cap_cutoff_enabled
_PAR_ENV, _ACC_ENV = "BRIDGE_MAX_PARALLEL_CALLS", "BRIDGE_ACCUMULATOR_MAX_KEYS"
_MAX_ENV = "AGY_MAX_TOOL_CALLS"


def _fn(name: str, req: list[str]) -> dict[str, Any]:
    props = {k: {"type": "string"} for k in req}
    p = {"type": "object", "properties": props, "required": req}
    return {"type": "function", "function": {"name": name, "parameters": p}}


_TOOLS = [_fn("bash", ["command", "description"]), _fn("read", ["path"])]


def _j(path: Path, data: dict[str, object]) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _srv() -> Any:
    name = "agy_bridge_server_cap_cutoff_test"
    if name not in sys.modules:
        os.environ.setdefault("AGY_BRIDGE_KEY", "test-key-cap-cutoff")
        spec = importlib.util.spec_from_file_location(name, _SRV_PATH)
        assert spec and spec.loader
        mod = sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return sys.modules[name]


def _chunks(text: str, mode: str) -> list[str]:
    if mode == "whole":
        return [text]
    if mode != "seeded":
        return [text[i : i + int(mode)] for i in range(0, len(text), int(mode))]
    rng, out, i = random.Random(42), [], 0
    while i < len(text):
        out.append(text[i : (i := i + rng.randint(1, 29))])
    return out


def _xml(name: str, **args: object) -> str:
    return f"<tool_call>{json.dumps({'name': name, 'arguments': args})}</tool_call>"


def _bargs(i: int, prefix: str = "echo ") -> dict[str, str]:
    return {"command": f"{prefix}{i}", "description": f"d{i}"}


def _burst(n: int) -> str:
    xs = [_xml("bash", **_bargs(i)) for i in range(n - 1)]
    return "\n".join([*xs, _xml("read", path="f.txt")]) + "\n<tool_"


def _iso(mp: MP, tmp: Path, cut: bool = False, extra: dict[str, str] | None = None):
    for k in (AGY_CFG_ENV, _MAX_ENV, "AGY_MAX_TOOL_BYTES", _CAP_ENV):
        mp.delenv(k, raising=False)
    base = {_HUB_ENV: str(tmp / "missing.json"), **({_CAP_ENV: "1"} if cut else {})}
    for k, v in (base | (extra or {})).items():
        mp.setenv(k, v)


def _turn(mp: MP, texts: list[str] | None = None) -> tuple[Any, list[Any], list[str]]:
    srv, logs, em = _srv(), [], []
    mp.setattr(srv, "_log", lambda m, *_a, **_kw: logs.append(str(m)))
    cb = (lambda t: texts.append(t) or True) if texts is not None else lambda _t: True
    return srv._ToolTurn(_TOOLS, cb, cb, lambda b: em.extend(b) or True), em, logs


def _feed(obj: Any, text: str, mode: str = "whole") -> list[Any]:
    res = [obj.feed(c) for c in _chunks(text, mode)]
    obj.finish()
    return res


@P("total", [65, 66])
@P("mode", ["whole", "1", "7", "17", "seeded"])
def test_cap_cutoff_64(monkeypatch: MP, tmp_path: Path, total: int, mode: str):
    _iso(monkeypatch, tmp_path, True)
    t, em, logs = _turn(monkeypatch)
    assert all(r is True for r in _feed(t, _burst(total), mode))
    assert t.error == "" and len(t.calls) == len(em) == 64
    assert [int(c["index"]) for c in em] == list(range(64))
    st = t.settle_decision()
    assert st.action == "forced_stop" and st.should_stop and st.tool_turn_stop
    assert st.tool_turn_clean_eof is False
    kw = {"state": "done", "rc": 0, "conversation_id": "cid-hot", "cid_valid": True}
    assert decide_session_commit(tool_turn_stop=st.tool_turn_stop, **kw) == "invalidate"
    clogs = [ln for ln in logs if "tool_call_cap_cutoff" in ln]
    assert len(clogs) == 1 and redact_log_text(clogs[0]) == clogs[0]


def test_cap_cutoff_parallel_batch_slices_to_exact_64(monkeypatch: MP, tmp_path: Path):
    _iso(monkeypatch, tmp_path, True)
    t, em, logs = _turn(monkeypatch)
    pre = "\n".join(_xml("bash", **_bargs(i)) for i in range(62))
    subs = [{"name": "bash", "arguments": _bargs(i, "p")} for i in range(5)]
    _feed(t, pre + "\n" + _xml("parallel", tool_uses=subs))
    assert t.error == "" and len(t.calls) == len(em) == 64
    assert [int(c["index"]) for c in em[-2:]] == [62, 63]
    want = "tool_call_cap_cutoff kind=calls accepted=64 observed=67 limit=64"
    assert any(want in ln for ln in logs)


@P("mode", ["whole", "1", "seeded"])
def test_cap_cutoff_disabled_legacy(monkeypatch: MP, tmp_path: Path, mode: str):
    _iso(monkeypatch, tmp_path, False)
    dec = cp.evaluate_call_cap(current_calls=64, incoming_calls=1, max_calls=64)
    assert (dec.action, dec.accept_count) == ("limit_error", 0)
    t, _, logs = _turn(monkeypatch)
    assert not _F_CAP() and not t._cap_cutoff_enabled
    _feed(t, _burst(65), mode)
    assert t.error and isinstance(err := t._limit_error, LimitErr) and not t._cap_cutoff
    assert (err.limit_kind, err.observed, err.limit) == ("calls", 65, 64)
    assert t.settle_decision().should_stop and t.error_body()["type"] == _ERR_T
    assert not any("tool_call_cap_cutoff" in ln for ln in logs)
    ll = [ln for ln in logs if "tool_call_limit exceeded" in ln]
    assert len(ll) == 1 and redact_log_text(ll[0]) == ll[0]


def test_bytes_limit_classification(monkeypatch: MP, tmp_path: Path) -> None:
    dec = cp.evaluate_bytes_cap(current_bytes=60, chunk_bytes=40, max_bytes=80)
    assert (dec.action, dec.limit_kind) == ("limit_error", "bytes")
    assert redact_log_text(dec.log_line) == dec.log_line
    kw = {"current_calls": 62, "incoming_calls": 5, "max_calls": 64}
    assert cp.evaluate_call_cap(**kw, cap_cutoff_enabled=True).accept_count == 2
    msg = "tool call buffer exceeded max bytes"
    for enabled in (True, False):
        _iso(monkeypatch, tmp_path, enabled, {"AGY_MAX_TOOL_BYTES": "80"})
        t, _, logs = _turn(monkeypatch)
        t.feed("я" * 50)
        err, b = t._limit_error, t.error_body()
        assert isinstance(err, LimitErr) and err.limit_kind == "bytes"
        assert b["type"] == _ERR_T and "malformed" not in str(b["message"]).lower()
        assert msg in str(b["detail"]) and msg in t.error
        assert any("tool_call_limit exceeded kind=bytes" in ln for ln in logs)


@P(("env_name", "reader"), [(_REP_ENV, _F_REP), (_CAP_ENV, _F_CAP)])
def test_kill_switch_flags_fail_closed(tmp_path: Path, env_name: str, reader: Any):
    cfg, link = tmp_path / "d.json", tmp_path / "l.json"
    assert not reader({}, cfg) and reader({env_name: "1"}, cfg)
    _j(cfg, {env_name: True})
    assert reader({}, cfg) and not reader({env_name: "0"}, cfg)
    _j(cfg, {env_name: False})
    assert not reader({env_name: "1"}, cfg)
    cfg.write_text("{broken json", encoding="utf-8")
    assert not reader({env_name: "1"}, cfg)
    link.symlink_to(_j(tmp_path / "r.json", {env_name: True}))
    assert not reader({env_name: "1"}, link)


@P("limit", [0, -1])
@P("cut", [False, True])
def test_nonpositive_limits(monkeypatch: MP, tmp_path: Path, limit: int, cut: bool):
    kw = {"current_calls": 0, "incoming_calls": 1, "max_calls": limit}
    dc = cp.evaluate_call_cap(**kw, cap_cutoff_enabled=cut)
    db = cp.evaluate_bytes_cap(current_bytes=0, chunk_bytes=1, max_bytes=limit)
    exp = ("limit_error", 0)
    assert (dc.action, dc.accept_count) == exp == (db.action, db.accept_count)
    _iso(monkeypatch, tmp_path, cut)
    (t, em, _), (tb, _, _) = _turn(monkeypatch), _turn(monkeypatch)
    t._max_calls, tb._max_bytes = limit, limit
    _feed(t, _xml("bash", command="echo blocked"))
    tb.feed("x")
    assert em == [] and t.calls == [] and t.error and not t._cap_cutoff
    assert tb.error and "max bytes" in tb.error


def test_cap_finish_reason_policy() -> None:
    rt, rg = cp.resolve_tool_turn_finish_reason, cp.resolve_graceful_finish_reason
    for c, cut, exp in ((1, 1, "tool_calls"), (0, 1, "length"), (0, 0, "stop")):
        assert rt(has_calls=bool(c), cap_cutoff=bool(cut)) == exp
    assert rg("length", has_calls=True) == "tool_calls"
    assert rg("stop", has_calls=False) == "stop"
    assert all(rg(r, has_calls=False) == "length" for r in ("length", "", "other"))


def test_cap_cutoff_suppresses_malformed_tail(monkeypatch: MP, tmp_path: Path):
    _iso(monkeypatch, tmp_path, True, {_REP_ENV: "1", _MAX_ENV: "2"})
    tag = "TRAILING_TEXT"
    tail = f'{tag}<tool_call>{{"name":"bash","arguments":{{"command":"broken'
    chunk = "".join(_xml("bash", command=f"echo {i}") for i in (1, 2, 3))
    t, em, _ = _turn(monkeypatch, texts := [])
    _feed(t, chunk + tail)
    assert t.error == "" and t._cap_cutoff and len(t.calls) == len(em) == 2
    assert not t._normalizer.has_open_tool_call() and tag not in "".join(texts)
    odd = '<tool_call>{"name":"bash","arguments":{"command":"echo "hi"}}</tool_call>'
    pc, pt = [], []
    p = ToolCallParser(
        pt.append, lambda c: pc.append(c) or p.suppress_tail(), strict_live=True
    )
    p.configure_json_repair(True)
    _feed(p, odd + tail)
    assert len(pc) == 1 and not p.has_open_tool_call() and tag not in "".join(pt)


@P(("agy_v", "hub_v"), [(True, False), (False, True)])
def test_config_split(monkeypatch: MP, tmp_path: Path, agy_v: bool, hub_v: bool):
    agy = _j(tmp_path / "agy.json", {_CAP_ENV: agy_v})
    hub = _j(tmp_path / "hub.json", {_CAP_ENV: hub_v})
    env = {AGY_CFG_ENV: str(agy), _HUB_ENV: str(hub), _MAX_ENV: "128"}
    _iso(monkeypatch, tmp_path, False, env)
    t, em, _ = _turn(monkeypatch)
    _feed(t, _burst(129))
    if agy_v:
        assert t._cap_cutoff_enabled and t._cap_cutoff and not t.error
        assert len(t.calls) == len(em) == 128 and t.settle_decision().tool_turn_stop
    else:
        assert not t._cap_cutoff_enabled and not t._cap_cutoff
        assert isinstance(t._limit_error, LimitErr) and t.error_body()["type"] == _ERR_T


def test_resilience_config_agy_vs_hub(monkeypatch: MP, tmp_path: Path) -> None:
    m, fe = "midstream_retry_enabled", srr.StreamResilienceConfig.from_env
    ek = "BRIDGE_STREAM_MIDSTREAM_RETRY_ENABLED"
    a1 = _j(tmp_path / "a1.json", {m: True, "idle_timeout_s": 111.0})
    h1 = _j(tmp_path / "h1.json", {m: False, "idle_timeout_s": 222.0})
    c = fe(env := {AGY_CFG_ENV: str(a1), _HUB_ENV: str(h1)})
    assert c.midstream_retry_enabled and c.idle_timeout_s == 111.0 and c.flag_enabled(m)
    ov, broken = srr.read_passthrough_timeout_overrides(env)
    assert not broken and ov["BRIDGE_IDLE_TIMEOUT_S"] == "222.0"
    a2, h2 = _j(tmp_path / "a2.json", {m: False}), _j(tmp_path / "h2.json", {m: True})
    c2 = fe({AGY_CFG_ENV: str(a2), _HUB_ENV: str(h2)})
    assert not c2.midstream_retry_enabled and not c2.flag_enabled(m)
    for k, v in ((ek, "false"), (AGY_CFG_ENV, str(a1)), (_HUB_ENV, str(h2))):
        monkeypatch.setenv(k, v)
    ce, c0, d = fe({ek: "true"}), fe({}), srr.StreamResilienceConfig()
    assert ce.midstream_retry_enabled and ce.flag_enabled(m)
    assert not c0.midstream_retry_enabled and not c0.flag_enabled(m)
    assert c0.idle_timeout_s == ce.idle_timeout_s == d.idle_timeout_s


def test_passthrough_limits_agy_cap(tmp_path: Path) -> None:
    a = _j(tmp_path / "agy_cap.json", {_MAX_ENV: 128})
    h = _j(tmp_path / "hub_cap.json", {_MAX_ENV: 512})
    l1 = _PT({AGY_CFG_ENV: str(a), _ACC_ENV: "64"})
    l2 = _PT({_HUB_ENV: str(h), _PAR_ENV: "32", _ACC_ENV: "32"})
    assert l1.accumulator_max_keys == l1.max_parallel_calls == 128
    assert l2.accumulator_max_keys == l2.max_parallel_calls == 512


@P("raw", ["abc", "0", "-1", "1000"])
def test_passthrough_limits_invalid_env_no_raise(raw: str) -> None:
    lim = _PT({_MAX_ENV: "64", _PAR_ENV: raw, _ACC_ENV: raw})
    exp = 512 if raw == "1000" else 64
    assert lim.max_parallel_calls == lim.accumulator_max_keys == exp <= 512


def test_tool_turn_ignores_hub(monkeypatch: MP, tmp_path: Path) -> None:
    hub = _j(tmp_path / "hub_c.json", {_MAX_ENV: 200, _CAP_ENV: True})
    _iso(monkeypatch, tmp_path, False, {_HUB_ENV: str(hub)})
    monkeypatch.setattr(_srv(), "DYNAMIC_CONFIG_PATH", tmp_path / "no_agy.json")
    t, _, _ = _turn(monkeypatch)
    assert t._max_calls == 64 and not t._cap_cutoff_enabled
    _feed(t, _burst(65))
    err = t._limit_error
    assert isinstance(err, LimitErr) and err.limit == 64 and not t._cap_cutoff


def test_atomic_replace_next_turn(monkeypatch: MP, tmp_path: Path) -> None:
    agy = _j(tmp_path / "agy_a.json", {_CAP_ENV: True})
    _iso(monkeypatch, tmp_path, False, {AGY_CFG_ENV: str(agy), _MAX_ENV: "2"})
    t1, e1, _ = _turn(monkeypatch)
    assert t1._cap_cutoff_enabled is True
    os.replace(_j(tmp_path / "agy_a.tmp", {_CAP_ENV: False}), agy)
    _feed(t1, _burst(3))
    assert t1.error == "" and t1._cap_cutoff and len(t1.calls) == len(e1) == 2
    t2, _, _ = _turn(monkeypatch)
    _feed(t2, _burst(3))
    assert isinstance(t2._limit_error, LimitErr) and not t2._cap_cutoff_enabled
    assert not t2._cap_cutoff and t2.error_body()["type"] == _ERR_T
