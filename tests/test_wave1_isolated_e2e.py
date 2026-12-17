"""Isolated Wave 1 E2E: kill-switches, B-14 canon guard, shadow DTO, spool, security ring."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import stat
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import server
from core import contract_shadow as cs
from core import defaults as D
from core.http_post_context import PostRequestContext
from core.http_post_dispatch import dispatch_post
from core.ingress_surrogate_guard import guard_route_payload
from core.request_telemetry import RequestTelemetryStore
from core.turn_owner_policy import hash_owner_token
from core.turn_session_manager import TurnSessionManager

ROOT = Path(__file__).resolve().parents[1]
WAVE1_FLAGS = (
    "BRIDGE_TELEMETRY_BRIDGES",
    "BRIDGE_CANON_HASH_DUAL_RUN",
    "BRIDGE_CANON_HASH_ENFORCE",
    "BRIDGE_CONTRACT_SHADOW",
    "BRIDGE_CONTRACT_ENFORCE",
)
HEAD = "Instructions from: /work/canon/AGENTS.md\n"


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


class _CountingLock:
    def __init__(self) -> None:
        self._lock, self.acquires = threading.Lock(), 0

    def __enter__(self) -> None:
        self._lock.acquire()
        self.acquires += 1

    def __exit__(self, *args: object) -> None:
        self._lock.release()


@pytest.fixture(autouse=True)
def _iso_wave1_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "no-dyn.json"))
    for f in (*WAVE1_FLAGS, "BRIDGE_TELEMETRY_ENABLED", "BRIDGE_TELEMETRY_SPOOL_DIR"):
        monkeypatch.delenv(f, raising=False)
    monkeypatch.setattr(server, "WORKSPACE", tmp_path / "ws")
    monkeypatch.setattr(server, "GUARD_CANON", str(tmp_path / "canon.md"))
    monkeypatch.setattr(server, "_canon_seen", {})
    monkeypatch.setattr(server, "_canon_cache", {"key": None, "digest": ""})
    cs.reset_shadow_metrics()
    yield
    cs.reset_shadow_metrics()


def _post_ctx(
    payload: dict[str, Any],
) -> tuple[PostRequestContext, list[tuple[int, str, str]]]:
    rej: list[tuple[int, str, str]] = []
    h: Any = SimpleNamespace(
        path="/v1/chat/completions",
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


def _bridge_fixtures(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ...]:
    c_mod = _load_mod("claude_p_w1_e2e", "bridges/claude-p-bridge/server.py")
    monkeypatch.setattr(c_mod, "_log", lambda _m: None)
    turn = SimpleNamespace(
        model="claude-sonnet", effort="medium", tag="t=1", chat_digest="deadbeef0123"
    )
    c_out: dict[str, Any] = dict(
        state="pump_error",
        rc=1,
        text="",
        usage={"input_tokens": 11, "output_tokens": 7},
        err="auth Bearer sk-test-secret-claude99",
    )
    a_mod = _load_mod(
        "agy_fin_w1_e2e", "bridges/agy-bridge/agy_runtime/turn_usage_finalize.py"
    )
    run = SimpleNamespace(
        req_id="r-1", turn_id="t-1", model="gemini-pro", started=time.monotonic() - 0.2
    )
    a_out: dict[str, object] = dict(
        state="agy_error",
        rc=1,
        text="partial",
        usage={"prompt_tokens": 20, "completion_tokens": 5},
        err="hdr Bearer sk-test-secret-agy88",
    )
    return c_mod, turn, c_out, a_mod, run, a_out


def test_p1_kill_switches_default_false_and_off_zero_side_effects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in WAVE1_FLAGS:
        assert name in D.__all__ and getattr(D, name) is False
    spool_dir = tmp_path / "spool-off"
    monkeypatch.setenv("BRIDGE_TELEMETRY_SPOOL_DIR", str(spool_dir))
    Path(server.GUARD_CANON).write_text("legacy body\n", encoding="utf-8")
    assert server._canon_digest() == hashlib.sha256(b"legacy body").hexdigest()
    rep = cs.observe_chat_request({"model": "", "messages": []})
    assert rep.mode is cs.ValidationMode.OFF and rep.ok is True
    assert not spool_dir.exists()


def test_p2_b14_strip_parity_and_locked_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    Path(server.GUARD_CANON).write_text("\n  canon-b14-body  \n\n", encoding="utf-8")
    digest = server._canon_digest()
    assert digest == hashlib.sha256(b"canon-b14-body").hexdigest()
    assert server._block_is_canon_only(HEAD + "canon-b14-body") is True
    spy = _CountingLock()
    monkeypatch.setattr(server, "_canon_seen_lock", spy)
    monkeypatch.setattr(server, "_canon_digest", lambda: digest)
    assert server._block_is_canon_only(HEAD + "canon-b14-body") is True
    after_block = spy.acquires
    assert after_block >= 1
    big = f"{HEAD}canon-b14-body\nInstructions from: /work/p/AGENTS.md\n" + ("x" * 400)
    out = server._truncate_instr_text(big, 200)
    assert spy.acquires > after_block and "canon-b14-body" in out


def test_p2_b14_dual_run_enforce_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    canon = Path(server.GUARD_CANON)
    canon.write_text("canon-v1\n", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_CANON_HASH_DUAL_RUN", "1")
    assert server._canon_digest() == hashlib.sha256(b"canon-v1").hexdigest()
    monkeypatch.setenv("BRIDGE_CANON_HASH_ENFORCE", "1")
    canon.write_text("canon-v2\n", encoding="utf-8")
    assert server._canon_digest() != hashlib.sha256(b"canon-v2").hexdigest()
    assert server._block_is_canon_only(HEAD + "canon-v1") is True
    assert server._block_is_canon_only(HEAD + "canon-v2") is True
    monkeypatch.delenv("BRIDGE_CANON_HASH_ENFORCE", raising=False)
    monkeypatch.delenv("BRIDGE_CANON_HASH_DUAL_RUN", raising=False)
    server._canon_seen.clear()
    server._canon_cache.update(key=None, digest="")
    server._canon_seen_load()
    assert server._block_is_canon_only(HEAD + "canon-v1") is True
    assert server._block_is_canon_only(HEAD + "canon-v2") is True


def test_p2_b14_multithread_race_free() -> None:
    Path(server.GUARD_CANON).write_text("canon-race\n", encoding="utf-8")
    server._canon_digest()
    errors: list[BaseException] = []
    block = f"{HEAD}canon-race\nInstructions from: /work/p/AGENTS.md\n" + ("z" * 300)

    def writer() -> None:
        try:
            for i in range(25):
                server._canon_seen_add(hashlib.sha256(f"c-{i}".encode()).hexdigest())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(40):
                assert server._block_is_canon_only(HEAD + "canon-race") is True
                server._truncate_instr_text(block, 200)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=fn) for fn in (writer, reader, reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
    assert errors == []


def test_p3_dispatch_post_shadow_enforce_and_extra_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved = 0

    def fake_resolve(_ctx: PostRequestContext) -> None:
        nonlocal resolved
        resolved += 1

    monkeypatch.setattr("core.http_post_dispatch.resolve_post_route", fake_resolve)
    bad = {"model": "", "messages": []}
    monkeypatch.setenv("BRIDGE_CONTRACT_SHADOW", "1")
    ctx_sh, rej_sh = _post_ctx(bad)
    dispatch_post(ctx_sh)
    assert (
        rej_sh == [] and resolved == 1 and cs.shadow_metrics_snapshot()["failed"] == 1
    )
    monkeypatch.setenv("BRIDGE_CONTRACT_ENFORCE", "1")
    ctx_en, rej_en = _post_ctx(bad)
    dispatch_post(ctx_en)
    assert (
        resolved == 1
        and len(rej_en) == 1
        and rej_en[0][:2] == (400, "contract_violation")
    )
    ctx_ok, rej_ok = _post_ctx(
        {"model": "m1", "messages": [{"role": "user", "content": "hi"}], "x_ext": 1}
    )
    dispatch_post(ctx_ok)
    assert rej_ok == [] and resolved == 2


def test_p4_bridges_ndjson_spool_redaction_and_ingest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spool_dir = tmp_path / "spool"
    monkeypatch.setenv("BRIDGE_TELEMETRY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SPOOL_DIR", str(spool_dir))
    c_mod, turn, c_out, a_mod, run, a_out = _bridge_fixtures(monkeypatch)
    c_mod.Handler._log_turn_done(turn, c_out, time.monotonic() - 0.1)
    a_mod.ensure_drained_before_usage(run, a_out, drain_max_s=0.05, enabled=False)
    segs = sorted(spool_dir.glob("spool-*.ndjson"))
    assert len(segs) == 2
    for seg in segs:
        assert stat.S_IMODE(seg.stat().st_mode) == 0o600
        raw = seg.read_text(encoding="utf-8")
        assert "sk-test-secret" not in raw and "[REDACTED]" in raw
    store = RequestTelemetryStore(
        str(tmp_path / "tel.duckdb"),
        autostart=False,
        enabled=True,
        spool_dir=str(spool_dir),
    )
    try:
        assert store.ensure_open() is True and store.flush() == 2
        rows = store._query("SELECT bridge_source, error_type FROM bridge_requests")
        assert {r["bridge_source"] for r in rows} == {"claude-p-bridge", "agy-bridge"}
        assert all("sk-test-secret" not in str(r["error_type"]) for r in rows)
    finally:
        store.close()
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "0")
    before = sum(p.stat().st_size for p in spool_dir.glob("spool-*.ndjson"))
    c_mod.Handler._log_turn_done(turn, c_out, time.monotonic())
    a_mod.ensure_drained_before_usage(run, a_out, drain_max_s=0.05, enabled=False)
    assert sum(p.stat().st_size for p in spool_dir.glob("spool-*.ndjson")) == before


def test_p5_security_ring_owner_surrogate_and_redacted_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_TURN_OWNER_SALT", "salt-alpha-1")
    h1, h2 = hash_owner_token("tok-owner-a"), hash_owner_token("tok-owner-b")
    monkeypatch.setenv("BRIDGE_TURN_OWNER_SALT", "salt-beta-2")
    assert hash_owner_token("tok-owner-a") != h1
    rej: list[tuple[int, str, str]] = []
    bad_req = {"model": "m1", "messages": [{"role": "user", "content": "x \ud800 y"}]}
    bad_route = SimpleNamespace(
        request=bad_req,
        reject=lambda st, code, msg: rej.append((st, code, msg)) or False,
    )
    assert guard_route_payload(bad_route) is False
    assert rej[0][:2] == (400, "invalid_unicode")
    mgr = TurnSessionManager()
    kw: dict[str, Any] = dict(
        model="m1",
        backend="b1",
        cwd="",
        messages=[{"role": "user", "content": "hi"}],
        scope_client_turn_id=True,
    )
    turn, attached = mgr.create_or_attach_turn(
        owner_token_hash=h1, requested_turn_id="ct-1", **kw
    )
    assert attached is False
    with pytest.raises(PermissionError):
        mgr.create_or_attach_turn(
            owner_token_hash=h2, requested_turn_id=turn.turn_id, **kw
        )
    snap = mgr.get_turn_snapshot(turn.turn_id, owner_token_hash=h1)
    assert "owner_token_hash" not in snap and snap["turn_id"] == turn.turn_id
