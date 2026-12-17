"""Cycle 2 regressions for PR-5 Wave 1 wiring (F-014, F-015, F-012/F-013, F-003, F-004/F-017, F-001/F-011)."""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import server
from core import claude_bridge_spool_emit as c_emit
from core import contract_shadow as cs
from core import wave1_contract_hook as w1_hook
from core.http_post_context import PostRequestContext
from core.http_post_dispatch import dispatch_post

ROOT = Path(__file__).resolve().parents[1]
HEAD = "Instructions from: /work/canon/AGENTS.md\n"
FLAGS = (
    "BRIDGE_TELEMETRY_BRIDGES",
    "BRIDGE_TELEMETRY_ENABLED",
    "BRIDGE_TELEMETRY_SPOOL_DIR",
    "BRIDGE_CANON_HASH_DUAL_RUN",
    "BRIDGE_CANON_HASH_ENFORCE",
    "BRIDGE_CONTRACT_SHADOW",
    "BRIDGE_CONTRACT_ENFORCE",
)


def _load_mod(name: str, rel: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    if rel.startswith("bridges/agy-bridge/"):
        bridge_root = str(ROOT / "bridges" / "agy-bridge")
        if bridge_root not in sys.path:
            sys.path.insert(0, bridge_root)
        package = rel[len("bridges/agy-bridge/"):].rsplit("/", 1)[0].replace("/", ".")
        mod.__package__ = package
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _iso_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "no-dyn.json"))
    for name in FLAGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server, "WORKSPACE", tmp_path / "ws")
    monkeypatch.setattr(server, "GUARD_CANON", str(tmp_path / "canon.md"))
    monkeypatch.setattr(server, "_canon_seen", {})
    monkeypatch.setattr(server, "_canon_cache", {"key": None, "digest": ""})
    cs.reset_shadow_metrics()
    yield
    cs.reset_shadow_metrics()


def _write_canon(body: str) -> str:
    Path(server.GUARD_CANON).write_text(body + "\n", encoding="utf-8")
    server._canon_cache.update(key=None, digest="")
    return server._canon_digest()


def _post_ctx(
    path: str, payload: dict[str, Any]
) -> tuple[PostRequestContext, list[tuple[int, str, str]]]:
    rej: list[tuple[int, str, str]] = []
    h: Any = SimpleNamespace(
        path=path,
        close_connection=False,
        _delivery_reserved=0,
        _active_managed_turn=None,
        _reject=lambda st, code, msg: rej.append((st, code, msg)),
    )
    host: Any = SimpleNamespace(
        _DELIVERY_BUDGET=SimpleNamespace(release=lambda _n: None), _budget=None
    )
    ctx = PostRequestContext(h, host)
    ctx.prepare_route(json.dumps(payload).encode("utf-8"), payload)
    return ctx, rej


def _spool_records(spool_dir: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for seg in sorted(spool_dir.glob("spool-*.ndjson")):
        for line in seg.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def test_f014_canon_seen_capacity_survives_enforce_rollback_and_next_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keep = 4
    monkeypatch.setattr(server, "CANON_SEEN_KEEP", keep)
    monkeypatch.setenv("BRIDGE_CANON_HASH_ENFORCE", "1")
    bodies = [f"canon-body-{i}" for i in range(keep)]
    for body in bodies:
        _write_canon(body)
    assert len(server._canon_seen) == 2 * keep
    assert all(server._block_is_canon_only(HEAD + b) for b in bodies)
    monkeypatch.delenv("BRIDGE_CANON_HASH_ENFORCE", raising=False)
    server._canon_seen.clear()
    server._canon_cache.update(key=None, digest="")
    server._canon_seen_load()
    assert all(server._block_is_canon_only(HEAD + b) for b in bodies)
    _write_canon("canon-body-after-rollback")
    assert len(server._canon_seen) <= 2 * keep
    expected_alive = (*bodies[1:], "canon-body-after-rollback")
    assert all(server._block_is_canon_only(HEAD + b) for b in expected_alive)
    assert server._block_is_canon_only(HEAD + bodies[0]) is False


def test_f014_canon_seen_zero_eviction_when_total_bodies_within_keep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keep = 4
    monkeypatch.setattr(server, "CANON_SEEN_KEEP", keep)
    monkeypatch.setenv("BRIDGE_CANON_HASH_ENFORCE", "1")
    enforced = [f"enforced-{i}" for i in range(keep - 1)]
    for body in enforced:
        _write_canon(body)
    monkeypatch.delenv("BRIDGE_CANON_HASH_ENFORCE", raising=False)
    _write_canon("legacy-fourth")
    assert len(server._canon_seen) <= 2 * keep
    for body in (*enforced, "legacy-fourth"):
        assert server._block_is_canon_only(HEAD + body) is True


def test_f015_agy_telemetry_off_preserves_sys_path_and_short_circuits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    a_mod = _load_mod(
        "agy_fin_f015", "bridges/agy-bridge/agy_runtime/turn_usage_finalize.py"
    )
    spool_calls = 0
    real_resolve = a_mod.resolve_spool_config

    def spy_resolve() -> Any:
        nonlocal spool_calls
        spool_calls += 1
        return real_resolve()

    monkeypatch.setattr(a_mod, "resolve_spool_config", spy_resolve)
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "0")
    stripped = [p for p in sys.path if Path(p).resolve() != ROOT.resolve()]
    monkeypatch.setattr(sys, "path", list(stripped))
    before = list(sys.path)
    run = SimpleNamespace(req_id="r-0", turn_id="t-0", model="gemini-pro", started=0.0)
    assert a_mod.emit_agy_turn_telemetry(run, {"state": "done", "rc": 0}) is False
    assert list(sys.path) == before and spool_calls == 0
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SPOOL_DIR", str(tmp_path / "spool-f015"))
    assert a_mod.emit_agy_turn_telemetry(run, {"state": "done", "rc": 0}) is True
    assert list(sys.path) == before and spool_calls == 1


def test_f012_f013_non_chat_posts_allowed_and_shadow_fail_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved = 0

    def fake_resolve(_ctx: PostRequestContext) -> None:
        nonlocal resolved
        resolved += 1

    monkeypatch.setattr("core.http_post_dispatch.resolve_post_route", fake_resolve)
    monkeypatch.setenv("BRIDGE_CONTRACT_ENFORCE", "1")
    for path in ("/v1/responses", "/v1/messages", "/v1/turns/t-1/cancel"):
        ctx, rej = _post_ctx(path, {"input": "non-chat"})
        dispatch_post(ctx)
        assert rej == []
    assert resolved == 3
    ctx_q, rej_q = _post_ctx(
        "/v1/chat/completions?trace=1", {"model": "", "messages": []}
    )
    dispatch_post(ctx_q)
    assert (
        resolved == 3
        and len(rej_q) == 1
        and rej_q[0][:2] == (400, "contract_violation")
    )
    monkeypatch.delenv("BRIDGE_CONTRACT_ENFORCE", raising=False)
    monkeypatch.setenv("BRIDGE_CONTRACT_SHADOW", "1")

    def boom(_req: Any) -> Any:
        raise RuntimeError("unexpected_validator_crash")

    monkeypatch.setattr(w1_hook, "observe_chat_request", boom)
    ctx_sh, rej_sh = _post_ctx("/v1/chat/completions", {"model": "m", "messages": []})
    dispatch_post(ctx_sh)
    assert rej_sh == [] and resolved == 4


def test_f003_bridge_emit_swallows_flag_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    c_mod = _load_mod("claude_p_f003", "bridges/claude-p-bridge/server.py")
    a_mod = _load_mod(
        "agy_fin_f003", "bridges/agy-bridge/agy_runtime/turn_usage_finalize.py"
    )
    monkeypatch.setattr(c_mod, "_log", lambda _m: None)

    def fail_flag() -> bool:
        raise RuntimeError("dynamic_config_boom")

    monkeypatch.setattr(c_emit, "bridge_telemetry_enabled", fail_flag)
    monkeypatch.setattr(a_mod, "bridge_telemetry_enabled", fail_flag)
    turn = SimpleNamespace(
        model="claude-sonnet", effort="low", tag="t=1", chat_digest=""
    )
    out: dict[str, Any] = {"state": "done", "rc": 0, "text": "ok", "usage": {}}
    assert c_emit.emit_claude_p_turn(turn, out, 0.05) is False
    c_mod.Handler._log_turn_done(turn, out, time.monotonic())
    run = SimpleNamespace(req_id="r", turn_id="t", model="gemini", started=0.0)
    assert a_mod.emit_agy_turn_telemetry(run, out) is False


def test_f004_f017_error_type_truncated_to_120_chars(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spool_dir = tmp_path / "spool-trunc"
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SPOOL_DIR", str(spool_dir))
    a_mod = _load_mod(
        "agy_fin_f017", "bridges/agy-bridge/agy_runtime/turn_usage_finalize.py"
    )
    long_err = "E" * 300
    turn = SimpleNamespace(model="claude-sonnet", chat_digest="abcdef0123456789")
    assert c_emit.emit_claude_p_turn(
        turn, {"state": "pump_error", "rc": 1, "err": long_err}, 0.1
    )
    run = SimpleNamespace(req_id="r-1", turn_id="t-1", model="gemini-pro", started=0.0)
    assert a_mod.emit_agy_turn_telemetry(
        run, {"state": "agy_error", "rc": 1, "err": long_err}
    )
    recs = _spool_records(spool_dir)
    assert {r["bridge_source"] for r in recs} == {"claude-p-bridge", "agy-bridge"}
    for rec in recs:
        assert isinstance(rec["error_type"], str) and len(rec["error_type"]) == 120


def test_f001_f011_agy_int_overflow_and_result_is_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spool_dir = tmp_path / "spool-f001"
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SPOOL_DIR", str(spool_dir))
    a_mod = _load_mod(
        "agy_fin_f001", "bridges/agy-bridge/agy_runtime/turn_usage_finalize.py"
    )
    for bad in (float("inf"), float("-inf"), float("nan"), "bad", True, None, object()):
        assert a_mod._int_or_zero(bad) == 0
    assert a_mod._agy_status_error(
        {"state": "done", "rc": 0, "result": {"is_error": False}}
    ) == (200, None)
    st, err = a_mod._agy_status_error(
        {"state": "done", "rc": 0, "result": {"is_error": True, "result": "tool_crash"}}
    )
    assert st == 502 and err == "done:tool_crash"
    run = SimpleNamespace(req_id="r-2", turn_id="t-2", model="gemini-pro", started=0.0)
    out: dict[str, object] = {
        "state": "done",
        "rc": 0,
        "result": {"is_error": True, "result": "tool_crash"},
        "usage": {"prompt_tokens": float("inf"), "completion_tokens": float("nan")},
    }
    assert a_mod.emit_agy_turn_telemetry(run, out) is True
    recs = _spool_records(spool_dir)
    assert len(recs) == 1
    assert recs[0]["status_code"] == 502 and recs[0]["error_type"] == "done:tool_crash"
    assert recs[0]["prompt_tokens"] == 0 and recs[0]["completion_tokens"] == 0


def test_agy_event_includes_model_and_caller_attrs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    a_mod = _load_mod("agy_fin_caller_model", "bridges/agy-bridge/agy_runtime/turn_usage_finalize.py")
    spool_dir = tmp_path / "spool-caller"
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SPOOL_DIR", str(spool_dir))
    run = SimpleNamespace(req_id="r-1", turn_id="t-1", model="gemini-4-neon", started=0.0,
                          subagent_id="panel-judge-k1", subagent_role="panel",
                          user_agent="Python-urllib/3.14", client_ip="127.0.0.1")
    assert a_mod.emit_agy_turn_telemetry(run, {"state": "done", "rc": 0, "result": {}}) is True
    rec = _spool_records(spool_dir)[0]
    assert rec["model"] == "gemini-4-neon" and rec["subagent_id"] == "panel-judge-k1" and rec["subagent_role"] == "panel"
