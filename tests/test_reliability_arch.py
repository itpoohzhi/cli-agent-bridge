"""VER-006: архитектурные инварианты надёжности agy-bridge (границы слоёв, parity, циклы, pool-ключи)."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from collections.abc import Callable
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any, NoReturn

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_AGY_DIR = _ROOT / "bridges" / "agy-bridge"
_RUNTIME = _AGY_DIR / "agy_runtime"
for _p in (str(_ROOT), str(_AGY_DIR)):
    if _p not in sys.path:
        sys.path.append(_p)

from agy_runtime import auth_generation as ag  # noqa: E402
from agy_runtime import turn_usage_finalize as tuf  # noqa: E402
from agy_runtime.persistent_standby_pool import StandbyProfileKey  # noqa: E402
from agy_runtime.persistent_worker_config import compute_env_digest  # noqa: E402
from agy_runtime.sse_stream_helpers import SseStreamSession  # noqa: E402
from agy_runtime.zero_canon_profile import agy_gemini_files  # noqa: E402
from core import sq_interactive_policy as sqp  # noqa: E402
from core.http_post_access import _penalty_allowed  # noqa: E402
from core.http_post_routing import selected_route_allowed  # noqa: E402
from core.request_id import current_request_id  # noqa: E402
from core.stdio_resident.types import SlotAffinityKey  # noqa: E402

_READ_CALLS = frozenset({"open", "read_text", "read_bytes"})
_CID = "bbdb91e5"
_INTERRUPTED = "The stream was interrupted. Please continue the task you were working on."

def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

def _imported_modules(tree: ast.AST) -> list[tuple[int, str, int]]:
    """Возвращает (lineno, модуль, level) для каждого import/from-import."""
    nodes = list(ast.walk(tree))
    plain = [(n.lineno, a.name, 0) for n in nodes if isinstance(n, ast.Import) for a in n.names]
    return plain + [(n.lineno, n.module or "", n.level) for n in nodes if isinstance(n, ast.ImportFrom)]

def test_core_never_imports_bridges() -> None:
    imports = [(p, i) for p in sorted((_ROOT / "core").rglob("*.py")) for i in _imported_modules(_tree(p))]
    assert [f"{p.relative_to(_ROOT)}:{ln} -> {m}" for p, (ln, m, lv) in imports if lv == 0 and m.split(".")[0] == "bridges"] == []

def test_auth_generation_imports_stdlib_only() -> None:
    path = _RUNTIME / "auth_generation.py"
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    bad = [
        f"{lineno}:{module or '.'}"
        for lineno, module, level in _imported_modules(_tree(path))
        if level > 0 or module.split(".")[0] not in stdlib
    ]
    assert bad == []

def test_auth_generation_never_reads_file_contents() -> None:
    """BND-004: токен строится только по os.stat, без open/read_text/read_bytes."""
    calls: list[str] = []
    for node in ast.walk(_tree(_RUNTIME / "auth_generation.py")):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if name in _READ_CALLS:
            calls.append(f"{node.lineno}:{name}")
    assert calls == []

def test_auth_relpaths_match_zero_canon_profile_output() -> None:
    base = Path("/h")
    gem, cli = base / ".gemini", base / ".gemini" / "antigravity-cli"
    pairs = agy_gemini_files(gem, cli, gem, cli)
    derived = tuple(str(src.relative_to(base)) for src, _dst in pairs)
    assert derived == ag.AUTH_RELPATHS
    assert len(set(derived)) == len(derived) == 7

def test_terminal_usage_dependency_is_one_directional() -> None:
    finalize = _imported_modules(_tree(_RUNTIME / "turn_usage_finalize.py"))
    assert not [m for _l, m, _lv in finalize if m.endswith("sse_stream_helpers")]
    helpers = _imported_modules(_tree(_RUNTIME / "sse_stream_helpers.py"))
    assert any(m.endswith("turn_usage_finalize") for _l, m, _lv in helpers)

@pytest.mark.parametrize(
    "order",
    [
        ("agy_runtime.sse_stream_helpers", "agy_runtime.turn_usage_finalize"),
        ("agy_runtime.turn_usage_finalize", "agy_runtime.sse_stream_helpers"),
    ],
)
def test_no_circular_import_in_fresh_interpreter(order: tuple[str, str]) -> None:
    code = (
        "import sys, importlib\n"
        f"sys.path[:0] = [{str(_AGY_DIR)!r}, {str(_ROOT)!r}]\n"
        f"[importlib.import_module(m) for m in {list(order)!r}]\n"
        "from agy_runtime.sse_stream_helpers import emit_terminal_chunk as a\n"
        "from agy_runtime.turn_usage_finalize import emit_terminal_chunk as b\nassert a is b\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert res.returncode == 0, res.stderr

def _keys(digest: str) -> tuple[StandbyProfileKey, SlotAffinityKey]:
    standby = StandbyProfileKey("m", "high", "/w", digest, "zero-canon", "ad")
    affinity = SlotAffinityKey("o", "chat", "agy", "m", "high", "/w", env_digest=digest)
    return standby, affinity

def _digest(home: Path) -> str:
    return compute_env_digest("plan", True, str(home))

def test_pool_keys_change_when_auth_token_changes(tmp_path: Path) -> None:
    ag.reset_auth_generation_state()
    try:
        before = _digest(tmp_path)
        target = tmp_path / ag.AUTH_RELPATHS[0]
        target.parent.mkdir(parents=True)
        target.write_bytes(b"token-v1")
        after = _digest(tmp_path)
        assert before != after
        assert _keys(before)[0] != _keys(after)[0]
        assert _keys(before)[1] != _keys(after)[1]
    finally:
        ag.reset_auth_generation_state()

def test_pool_keys_change_when_quota_outcome_bumps_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_AUTH_QUOTA_BUMP_COOLDOWN_S", "0")
    ag.reset_auth_generation_state()
    try:
        before = _digest(tmp_path)
        assert ag.note_turn_outcome({"state": "done"}, home=tmp_path) == 0
        assert _digest(tmp_path) == before
        assert ag.note_turn_outcome({"state": "capacity_exhausted"}, home=tmp_path) == 1
        after = _digest(tmp_path)
        assert after != before
        assert _keys(before)[0] != _keys(after)[0]
        assert _keys(before)[1] != _keys(after)[1]
    finally:
        ag.reset_auth_generation_state()

def _raise() -> NoReturn:
    raise RuntimeError("property accessor boom")

class _RunUsageSnapshotRaises:
    clean_home = ""
    _tail = NS(base_idx=0, _transcript_file=lambda: None)

    @property
    def usage_snapshot(self) -> object:
        return _raise()

class _RunTailRaises:
    clean_home = ""

    @property
    def usage_snapshot(self) -> object:
        return lambda: NS(last_step_usage=None)

    @property
    def _tail(self) -> object:
        return _raise()

class _RunBoolRaises:
    clean_home = ""

    def __bool__(self) -> bool:
        return _raise()

class _MetricRunRaisesHandler:
    _usage_payload = staticmethod(lambda *_a: {})

    @property
    def _metric_run(self) -> object:
        return _raise()

class _DoubleStream:
    """Минимальный дубль SseStreamSession для emit_terminal_chunk."""

    def __init__(self, hooks: tuple[object, ...], handler: object | None = None) -> None:
        self.ctx: dict[str, object] = {}
        self.frames: list[dict[str, object]] = []
        self.handler = handler or NS(_usage_payload=lambda *_a: {})
        self.hooks = hooks

    def chunk(self, delta: dict[str, object], finish: object = None, **extras: object) -> str:
        return json.dumps({"delta": delta, "finish": finish, **extras})

    def flush_compaction_guard(self) -> bool:
        return True

    def emit(self, data: str) -> bool:
        self.frames.append(json.loads(data))
        return True

def _log_raising(msg: str) -> None:
    if "terminal_usage_source=" in msg:
        raise RuntimeError("log hook boom")

def _session(run: object, logs: list[str], wire: list[str], log_hook: Callable[[str], None]) -> SseStreamSession:
    handler = NS(wfile=None, send_response=lambda *_a: None, send_header=lambda *_a: None, end_headers=lambda: None,
                 _arm_flush_window=lambda _c: None, _graceful_notice=lambda r, _l: f"[graceful:{r}]", _usage_payload=lambda *_a: {},
                 close_connection=False, _metric_run=run, _emit=lambda data: wire.append(data) or True, _error_body=lambda out, _e: out.get("error"))
    return SseStreamSession(handler, {"model": "m"}, (lambda _k, default=False: True, log_hook, lambda: "stop"))

def _finish_frames(wire: list[str]) -> list[dict[str, Any]]:
    frames = [json.loads(w[6:]) for w in wire if w.startswith("data: {")]
    return [f for f in frames if f["choices"][0]["finish_reason"]]

@pytest.mark.parametrize("run_cls", [_RunUsageSnapshotRaises, _RunTailRaises, _RunBoolRaises])
def test_terminal_usage_survives_raising_run_property(run_cls: type) -> None:
    stream = _DoubleStream((lambda *_a: False, [].append))
    assert tuf.emit_terminal_chunk(stream, "stop", _CID, {}, run_cls()) is True
    assert stream.frames[-1]["finish"] == "stop" and "usage" not in stream.frames[-1]
    wire: list[str] = []
    session = _session(run_cls(), [], wire, lambda _m: None)
    assert session.on_text("partial") is True
    session.finalize_stream({"state": "agy_error", "err": _INTERRUPTED, "conversation_id": _CID})
    assert len(_finish_frames(wire)) == 1 and "usage" not in _finish_frames(wire)[0]
    assert wire[-1] == "data: [DONE]\n\n"

def test_terminal_usage_survives_raising_metric_run_property() -> None:
    stream = _DoubleStream((lambda *_a: False, [].append), _MetricRunRaisesHandler())
    assert tuf.emit_terminal_chunk(stream, "stop", _CID, {}) is True
    assert stream.frames[-1]["finish"] == "stop" and stream.frames[-1]["conversation_id"] == _CID

def test_terminal_chunk_survives_raising_log_hook() -> None:
    stream = _DoubleStream((lambda *_a: False, _log_raising))
    assert tuf.emit_terminal_chunk(stream, "stop", _CID, {}, NS(usage_snapshot=lambda: None, _tail=None)) is True
    assert stream.frames[-1]["finish"] == "stop"
    wire: list[str] = []
    session = _session(NS(usage_snapshot=lambda: None, _tail=None, clean_home=""), [], wire, _log_raising)
    assert session.on_text("partial") is True
    session.finalize_stream({"state": "agy_error", "err": _INTERRUPTED, "conversation_id": _CID})
    assert len(_finish_frames(wire)) == 1 and wire[-1] == "data: [DONE]\n\n"

def _route() -> Any:
    return NS(model_id="m", model={"backend": "b"}, handler=NS(headers={}), ingress=type("Ing", (), {"deferred_passthrough_auth": False})(), host=NS())

def _arm_bypass(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    for key, val in ((sqp.FLAG, "1"), (sqp.MAX_REQUESTS, "1"), (sqp.WINDOW_S, "60")):
        monkeypatch.setenv(key, val)
    request.addfinalizer(sqp.reset_interactive_bypass_state)
    sqp.reset_interactive_bypass_state()

def test_inflight_ingress_grant_survives_success_reset(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Review-Fix #7: reset(model) не отзывает грант уже допущенного HTTP-запроса."""
    _arm_bypass(monkeypatch, request)
    monkeypatch.setattr(sqp, "is_penalized_route", lambda *_a: True)
    route_a, route_b = _route(), _route()
    assert _penalty_allowed(route_a, "m") is True
    sqp.record_interactive_success("m")
    assert _penalty_allowed(route_b, "m") is True
    assert selected_route_allowed(route_a) is True
    assert selected_route_allowed(route_b) is True and sqp._LIMITER.allow("m", _route().ingress) is False

def test_stale_live_observation_cannot_wipe_newer_bypass_budget(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Review-Fix #8: версионный CAS-reset — устаревший LIVE не стирает бюджет конкурента."""
    _arm_bypass(monkeypatch, request)
    penalized = [False]
    monkeypatch.setattr(sqp, "is_penalized_route", lambda *_a: penalized[0])

    def b_arrives_mid_check(_model: str) -> bool:
        penalized[0] = True
        assert sqp.try_allow_interactive(_route(), "g") is True  # B съел единственный токен
        return False

    monkeypatch.setattr(sqp, "_model_pairs_denied", b_arrives_mid_check)
    assert sqp.try_allow_interactive(_route(), "g") is False  # A: LIVE, reset по устаревшей версии — no-op
    assert sqp.try_allow_interactive(_route(), "g") is False  # C: бюджет не стёрт

def test_stale_success_cannot_wipe_newer_bypass_budget(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Review-Fix #9: успех устаревшего запроса A не стирает бюджет, выданный позже запросу B."""
    _arm_bypass(monkeypatch, request)
    penalized = [False]
    monkeypatch.setattr(sqp, "is_penalized_route", lambda *_a: penalized[0])
    monkeypatch.setattr(sqp, "_model_pairs_denied", lambda _m: False)
    ctxs = {name: copy_context() for name in "ABCD"}

    def at(name: str, fn: Callable[[], object]) -> object:
        _ = ctxs[name].run(current_request_id.set, f"req-{name}-00001")
        return ctxs[name].run(fn)

    admit = lambda: sqp.try_allow_interactive(_route(), "g")  # noqa: E731
    succeed = lambda: sqp.record_interactive_success("m")  # noqa: E731  # SUCCESS_HOOKS runtime
    assert at("A", admit) is False  # A вошёл до штрафа, наблюдает версию 0
    penalized[0] = True
    assert at("B", admit) is True  # B съел единственный токен (MAX_REQUESTS=1)
    _ = at("A", succeed)  # устаревший успех A обязан быть no-op
    assert at("C", admit) is False  # бюджет B цел
    _ = at("B", succeed)  # собственный успех B освобождает свой грант
    assert at("D", admit) is True
