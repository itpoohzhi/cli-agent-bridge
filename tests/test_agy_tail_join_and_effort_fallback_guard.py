"""Детерминированные регрессии на effort-reject fallback guard и terminal_drain join."""

from __future__ import annotations

import ast
import importlib.util
import json
import queue
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast, final

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
_AGY_DIR = str(ROOT / "bridges" / "agy-bridge")
if _AGY_DIR not in sys.path:
    sys.path.append(_AGY_DIR)

from agy_runtime import effort_reject_fallback as erf  # noqa: E402
from agy_runtime.turn_usage_finalize import ensure_drained_before_usage  # noqa: E402

REJECT_NEON = '--effort is not supported for model "gemini-4-neon"'
_SRV_MOD: ModuleType | None = None


def _noop(*_args: object, **_kwargs: object) -> None:
    return None


def _fallback_getattr(_self: object, _name: str) -> Callable[..., None]:
    return _noop


def _call_run_once(handler: object, ctx: dict[str, object]) -> dict[str, object]:
    fn = cast(Callable[..., dict[str, object]], getattr(handler, "_run_once_impl"))
    return fn(ctx, _noop, _noop, _noop, _noop)


def _call_terminal_drain(run: object, budget_s: float) -> list[tuple[str, object]]:
    fn = cast(Callable[[float], list[tuple[str, object]]], getattr(run, "terminal_drain"))
    return fn(budget_s)


def _identity_delivered(_c: object, _o: object, delivered: bool) -> bool:
    return delivered


def _load_server() -> ModuleType:
    global _SRV_MOD
    if _SRV_MOD is None:
        spec = importlib.util.spec_from_file_location(
            "_agy_srv_dual_fix", ROOT / "bridges" / "agy-bridge" / "server.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        _SRV_MOD = mod
    return _SRV_MOD


@pytest.fixture(autouse=True)
def _clean_effort_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(erf.FLAG_EFFORT_REJECT_FALLBACK, raising=False)
    erf.clear_effort_rejections_for_tests()


def _cfg(tmp_path: Path, *, enabled: bool = True) -> Path:
    path = tmp_path / "dynamic_config.json"
    _ = path.write_text(
        json.dumps({"effort_reject_fallback_enabled": enabled}), encoding="utf-8"
    )
    return path


@final
class _Stub:
    def __init__(self, **kw: object) -> None:
        self.__dict__.update(kw)

    def __getattr__(self, _name: str) -> Callable[..., None]:
        return _noop


@final
class _FakeProbe:
    def __init__(self, status: str) -> None:
        self.status: str = status
        self.calls: list[tuple[object, bool]] = []

    def get(self, scope: object, *, force: bool = False) -> SimpleNamespace:
        self.calls.append((scope, force))
        return SimpleNamespace(status=self.status)


def _setup_run_once_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    outs: list[dict[str, object]],
    err_boxes: list[list[str]],
    probe: _FakeProbe,
    preflight_enabled: bool = True,
) -> tuple[object, list[str]]:
    srv = _load_server()
    cfg = _cfg(tmp_path, enabled=True)
    monkeypatch.setattr(srv, "DYNAMIC_CONFIG_PATH", cfg)
    monkeypatch.setattr(srv, "_LIVE_CATALOG_PROBE", probe)
    monkeypatch.setattr(srv, "_live_catalog_preflight_enabled", lambda: preflight_enabled)
    monkeypatch.setattr(srv, "_catalog_scope", lambda: ("bin-sha", "host:default:"))

    def _admit(*_a: object, **_k: object) -> SimpleNamespace:
        return SimpleNamespace(admitted=True, ticket_id="t", retry_after_s=0.0)

    def _take_false(*_a: object, **_k: object) -> bool:
        return False

    def _usage_drain(**_k: object) -> tuple[bool, float]:
        return (False, 0.0)

    def _cloud_mode(_e: object) -> str:
        return "test"

    def _pause(_a: object) -> float:
        return 0.0

    def _allow_retry(**_k: object) -> tuple[bool, str]:
        return (True, "")

    def _empty_chat_key(_c: object) -> str:
        return ""

    def _budget(*_a: object, **_k: object) -> SimpleNamespace:
        return SimpleNamespace(allow_retry=True, attempt_s=0.0)

    monkeypatch.setattr(srv, "_hygiene_rt", lambda: _Stub(acquire=_admit))
    monkeypatch.setattr(
        srv,
        "_TURN_RESILIENCE",
        _Stub(take=_take_false, delivered_after_commit=_identity_delivered),
    )
    monkeypatch.setattr(
        srv,
        "_lsc",
        _Stub(usage_drain_settings=_usage_drain, classify_cloud_mode=_cloud_mode),
    )
    monkeypatch.setattr(srv, "_u_fin", _Stub())
    monkeypatch.setattr(srv, "_p12_seam", lambda: _Stub())
    patches: dict[str, object] = {
        "_launcher": lambda: None,
        "_retry_credit": lambda: None,
        "_retry_take": lambda: False,
        "_retry_pause_s": _pause,
        "_incident_retry_allowed": _take_false,
        "_is_cli_rejection_outcome": _take_false,
        "_build_timeout_policy": _noop,
        "should_allow_retry_attempt": _allow_retry,
        "capture_run_identity": _noop,
        "resolve_run_chat_key": _empty_chat_key,
        "_log": _noop,
        "calculate_retry_budget": _budget,
    }
    for name, val in patches.items():
        monkeypatch.setattr(srv, name, val)

    efforts: list[str] = []
    run_idx = 0

    def _make_run(_p: object, _m: object, e: str, *_a: object, **_k: object) -> SimpleNamespace:
        nonlocal run_idx
        box = err_boxes[run_idx] if run_idx < len(err_boxes) else []
        run_idx += 1
        return SimpleNamespace(
            effort=e,
            err_box=list(box),
            _persistent_mode=False,
            proc=SimpleNamespace(pid=0, poll=lambda: None),
            close=lambda: None,
        )

    monkeypatch.setattr(srv, "Run", _make_run)
    cls = next(
        v
        for v in cast("dict[str, object]", vars(srv)).values()
        if isinstance(v, type) and "_run_once_impl" in v.__dict__
    )
    handler_type = type("_Handler", (cls,), {"__getattr__": _fallback_getattr})
    handler: object = object.__new__(handler_type)
    setattr(handler, "_registry_job", None)
    setattr(handler, "_acquire_slot", _empty_chat_key)

    def _execute(run: object, *_a: object, **_k: object) -> dict[str, object]:
        efforts.append(str(cast(object, getattr(run, "effort", ""))))
        return dict(outs[len(efforts) - 1])

    setattr(handler, "_execute", _execute)
    return handler, efforts


@pytest.mark.parametrize(
    "sample",
    [
        "FetchAvailableModels failed: rpc error",
        "failed to poll FetchAvailableModels after 3 tries",
        "failed to get load code assist response",
        "failed to get model infos from upstream",
        "failed to get model config for neon",
        "Singleflight refresh failed: timeout",
        "catalog state empty_or_unparseable_catalog",
        "geo-router: route circuit breaker open",
        "error=route_unavailable",
        "502 proxy_unavailable",
        "proxy_connect_failed on :10830",
        "upstream_unreachable",
        "TLS handshake: SSLError",
        "SSLError: unexpected eof",
        "ConnectionResetError: [Errno 54]",
        "HTTP 502 Bad Gateway",
        "HTTP 503",
        "code 502",
        "code 503",
        "status 502",
        "status 503",
        "502 Server Error: Bad Gateway",
        "503 Service Unavailable",
    ],
)
def test_is_catalog_or_network_error_detects_known_signatures(sample: str) -> None:
    assert erf.is_catalog_or_network_error(sample) is True


@pytest.mark.parametrize(
    "sample",
    [
        None,
        "",
        "   ",
        0,
        REJECT_NEON,
        '--effort is not supported for model "gemini-4-carbon"',
        "invalid argument: unknown flag",
    ],
)
def test_is_catalog_or_network_error_ignores_non_network_values(sample: object) -> None:
    assert erf.is_catalog_or_network_error(sample) is False


def test_should_fallback_blocks_network_or_catalog_errors_in_err_and_stderr(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path, enabled=True)
    probe_called = False

    def _probe() -> bool:
        nonlocal probe_called
        probe_called = True
        return True

    out_combined: dict[str, object] = {
        "state": "agy_error",
        "err": f"{REJECT_NEON}; FetchAvailableModels failed: 502 proxy_unavailable",
    }
    assert (
        erf.should_fallback_effortless(
            out_combined,
            "high",
            already_retried=False,
            config_path=cfg,
            catalog_status="ok",
            catalog_healthy=_probe,
        )
        is False
    )
    out_plain: dict[str, object] = {"state": "agy_error", "err": REJECT_NEON}
    assert (
        erf.should_fallback_effortless(
            out_plain,
            "high",
            already_retried=False,
            config_path=cfg,
            catalog_status="ok",
            stderr="503 route circuit breaker open",
            catalog_healthy=_probe,
        )
        is False
    )
    out_with_stderr: dict[str, object] = {
        "state": "agy_error",
        "err": REJECT_NEON,
        "stderr": "TLS handshake: SSLError",
    }
    assert (
        erf.should_fallback_effortless(
            out_with_stderr,
            "high",
            already_retried=False,
            config_path=cfg,
            catalog_status="ok",
            catalog_healthy=_probe,
        )
        is False
    )
    assert probe_called is False


@pytest.mark.parametrize("status", ["error", "stale", "unavailable", ""])
def test_should_fallback_blocks_degraded_catalog_status_without_probing(
    tmp_path: Path, status: str
) -> None:
    cfg = _cfg(tmp_path, enabled=True)
    probe_called = False

    def _probe() -> bool:
        nonlocal probe_called
        probe_called = True
        return True

    out: dict[str, object] = {"state": "agy_error", "err": REJECT_NEON}
    assert (
        erf.should_fallback_effortless(
            out,
            "high",
            already_retried=False,
            config_path=cfg,
            catalog_status=status,
            catalog_healthy=_probe,
        )
        is False
    )
    assert probe_called is False


def test_should_fallback_respects_catalog_healthy_probe_and_positive_control(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path, enabled=True)
    out: dict[str, object] = {"state": "agy_error", "err": REJECT_NEON}
    assert (
        erf.should_fallback_effortless(
            out,
            "high",
            already_retried=False,
            config_path=cfg,
            catalog_status="ok",
            catalog_healthy=lambda: False,
        )
        is False
    )
    assert (
        erf.should_fallback_effortless(
            out,
            "high",
            already_retried=False,
            config_path=cfg,
            catalog_status="ok",
            catalog_healthy=lambda: True,
        )
        is True
    )
    assert (
        erf.should_fallback_effortless(
            out, "high", already_retried=False, config_path=cfg
        )
        is True
    )


def test_run_once_blocks_effort_fallback_on_stderr_network_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _FakeProbe("ok")
    handler, efforts = _setup_run_once_harness(
        tmp_path,
        monkeypatch,
        outs=[{"state": "agy_error", "err": REJECT_NEON, "rc": 1}],
        err_boxes=[["FetchAvailableModels failed: 503 route circuit breaker open"]],
        probe=probe,
    )
    ctx: dict[str, object] = {
        "model": "gemini-4-neon",
        "effort": "high",
        "effort_source": "live_catalog",
        "catalog_status": "ok",
        "tag": "t-net",
        "model_len": 10,
        "prompt": "hi",
        "tools_count": 0,
        "cwd": str(tmp_path),
        "stream_resilience_enabled": False,
        "conversation_id": "",
        "turn_id": "",
    }
    res = _call_run_once(handler, ctx)
    assert efforts == ["high"]
    assert res["state"] == "agy_error"
    assert ctx["effort"] == "high"
    assert erf.is_effort_rejected("gemini-4-neon", "high") is False
    assert probe.calls == []


def test_run_once_blocks_effort_fallback_on_degraded_preflight_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _FakeProbe("ok")
    handler, efforts = _setup_run_once_harness(
        tmp_path,
        monkeypatch,
        outs=[{"state": "agy_error", "err": REJECT_NEON, "rc": 1}],
        err_boxes=[[]],
        probe=probe,
    )
    ctx: dict[str, object] = {
        "model": "gemini-4-neon",
        "effort": "high",
        "effort_source": "static_policy",
        "catalog_status": "stale",
        "tag": "t-stale",
        "model_len": 10,
        "prompt": "hi",
        "tools_count": 0,
        "cwd": str(tmp_path),
        "stream_resilience_enabled": False,
        "conversation_id": "",
        "turn_id": "",
    }
    res = _call_run_once(handler, ctx)
    assert efforts == ["high"]
    assert res["state"] == "agy_error"
    assert ctx["effort"] == "high"
    assert erf.is_effort_rejected("gemini-4-neon", "high") is False
    assert probe.calls == []


def test_run_once_blocks_effort_fallback_when_forced_live_probe_unhealthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _FakeProbe("error")
    handler, efforts = _setup_run_once_harness(
        tmp_path,
        monkeypatch,
        outs=[{"state": "agy_error", "err": REJECT_NEON, "rc": 1}],
        err_boxes=[[]],
        probe=probe,
    )
    ctx: dict[str, object] = {
        "model": "gemini-4-neon",
        "effort": "high",
        "effort_source": "live_catalog",
        "catalog_status": "ok",
        "tag": "t-probe-fail",
        "model_len": 10,
        "prompt": "hi",
        "tools_count": 0,
        "cwd": str(tmp_path),
        "stream_resilience_enabled": False,
        "conversation_id": "",
        "turn_id": "",
    }
    res = _call_run_once(handler, ctx)
    assert efforts == ["high"]
    assert res["state"] == "agy_error"
    assert ctx["effort"] == "high"
    assert erf.is_effort_rejected("gemini-4-neon", "high") is False
    assert len(probe.calls) == 1 and probe.calls[0][1] is True


def test_run_once_allows_genuine_effort_fallback_when_catalog_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _FakeProbe("ok")
    handler, efforts = _setup_run_once_harness(
        tmp_path,
        monkeypatch,
        outs=[
            {"state": "agy_error", "err": REJECT_NEON, "rc": 1},
            {"state": "done", "text": "ok"},
        ],
        err_boxes=[[], []],
        probe=probe,
    )
    ctx: dict[str, object] = {
        "model": "gemini-4-neon",
        "effort": "high",
        "effort_source": "live_catalog",
        "catalog_status": "ok",
        "tag": "t-genuine",
        "model_len": 10,
        "prompt": "hi",
        "tools_count": 0,
        "cwd": str(tmp_path),
        "stream_resilience_enabled": False,
        "conversation_id": "",
        "turn_id": "",
    }
    res = _call_run_once(handler, ctx)
    assert efforts == ["high", "off"]
    assert res["state"] == "done"
    assert ctx["effort"] == "off"
    assert ctx["effort_source"] == "effort_reject_fallback"
    assert erf.is_effort_rejected("gemini-4-neon", "high") is True
    assert len(probe.calls) == 1 and probe.calls[0][1] is True


def test_do_post_persists_preflight_catalog_status_in_ctx() -> None:
    src = (ROOT / "bridges" / "agy-bridge" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    do_post = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "do_POST"
    )
    ctx_dicts = [
        node.value
        for node in ast.walk(do_post)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "ctx" for t in node.targets)
        and isinstance(node.value, ast.Dict)
    ]
    assert ctx_dicts
    keys_to_src = {
        k.value: ast.unparse(v)
        for d in ctx_dicts
        for k, v in zip(d.keys, d.values, strict=True)
        if isinstance(k, ast.Constant) and isinstance(k.value, str)
    }
    assert "catalog_status" in keys_to_src
    assert "preflight_adm.catalog_status" in keys_to_src["catalog_status"]


def _make_minimal_run(
    thread: object,
) -> tuple[object, threading.Event, queue.Queue[tuple[str, object]]]:
    srv = _load_server()
    run_cls = cast(type[object], getattr(srv, "Run"))
    run: object = object.__new__(run_cls)
    proc_done = threading.Event()
    q: queue.Queue[tuple[str, object]] = queue.Queue()
    setattr(run, "usage_enabled", False)
    setattr(run, "_tail", SimpleNamespace(thread=thread, drain_deadline=0.0))
    setattr(run, "_proc_done", proc_done)
    setattr(run, "_emit_lock", threading.Lock())
    setattr(run, "drain_closed", False)
    setattr(run, "_done_put", False)
    setattr(run, "q", q)
    return run, proc_done, q


def test_run_terminal_drain_handles_unstarted_tail_thread_without_runtime_error() -> None:
    unstarted = threading.Thread(target=lambda: None, daemon=True)
    assert unstarted.ident is None
    run, proc_done, q = _make_minimal_run(unstarted)
    q.put(("text", "partial"))
    events = _call_terminal_drain(run, 0.2)
    assert events == [("text", "partial")]
    assert proc_done.is_set() is True
    assert bool(cast(object, getattr(run, "drain_closed"))) is True
    assert bool(cast(object, getattr(run, "_done_put"))) is True


def test_run_terminal_drain_handles_none_and_current_thread() -> None:
    run_none, _, q_none = _make_minimal_run(None)
    q_none.put(("reasoning", "r1"))
    assert _call_terminal_drain(run_none, 0.2) == [("reasoning", "r1")]

    run_self, _, q_self = _make_minimal_run(threading.current_thread())
    q_self.put(("text", "t1"))
    assert _call_terminal_drain(run_self, 0.2) == [("text", "t1")]


def test_run_terminal_drain_joins_started_tail_thread_positive_control() -> None:
    started_ev = threading.Event()
    holder: list[tuple[threading.Event, queue.Queue[tuple[str, object]]]] = []

    def _worker() -> None:
        started_ev.set()
        proc_done_ref, q_ref = holder[0]
        _ = proc_done_ref.wait(timeout=1.0)
        q_ref.put(("text", "flushed-tail"))

    thr = threading.Thread(target=_worker, daemon=True)
    run, proc_done, q = _make_minimal_run(thr)
    holder.append((proc_done, q))
    thr.start()
    assert started_ev.wait(timeout=1.0) is True
    events = _call_terminal_drain(run, 1.0)
    assert thr.is_alive() is False
    assert events == [("text", "flushed-tail")]


def test_ensure_drained_before_usage_skips_unstarted_and_current_thread() -> None:
    unstarted = threading.Thread(target=lambda: None, daemon=True)
    drain_calls: list[float] = []

    @final
    class _RunUnstarted:
        _tail: SimpleNamespace = SimpleNamespace(thread=unstarted)

        def terminal_drain(self, rem: float) -> list[tuple[str, str]]:
            drain_calls.append(rem)
            return [("text", "d1")]

    out_u: dict[str, object] = {"state": "done", "tool_turn_stop": True}
    assert (
        ensure_drained_before_usage(
            _RunUnstarted(), out_u, drain_max_s=0.5, clock=lambda: 10.0
        )
        is True
    )
    assert drain_calls == [0.5]
    assert out_u["retained_events"] == [("text", "d1")]

    @final
    class _RunSelf:
        _tail: SimpleNamespace = SimpleNamespace(thread=threading.current_thread())

        def terminal_drain(self, _rem: float) -> list[tuple[str, str]]:
            return []

    out_s: dict[str, object] = {"state": "done", "tool_turn_clean_eof": True}
    assert (
        ensure_drained_before_usage(
            _RunSelf(), out_s, drain_max_s=0.5, clock=lambda: 10.0
        )
        is True
    )


def test_ensure_drained_before_usage_joins_started_and_fake_thread_positive() -> None:
    finished = threading.Event()

    def _worker() -> None:
        finished.set()

    real_thr = threading.Thread(target=_worker, daemon=True)
    real_thr.start()
    assert finished.wait(timeout=1.0) is True

    @final
    class _RunReal:
        _tail: SimpleNamespace = SimpleNamespace(thread=real_thr)

        def terminal_drain(self, _rem: float) -> list[tuple[str, str]]:
            return []

    out_r: dict[str, object] = {"state": "done", "tool_turn_stop": True}
    assert (
        ensure_drained_before_usage(
            _RunReal(), out_r, drain_max_s=0.5, clock=lambda: 10.0
        )
        is True
    )
    assert real_thr.is_alive() is False

    fake_joins: list[float | None] = []

    @final
    class _FakeThread:
        def join(self, timeout: float | None = None) -> None:
            fake_joins.append(timeout)

    @final
    class _RunFake:
        tail: SimpleNamespace = SimpleNamespace(thread=_FakeThread())

        def terminal_drain(self, _rem: float) -> list[tuple[str, str]]:
            return []

    out_f: dict[str, object] = {"state": "done", "tool_turn_stop": True}
    assert (
        ensure_drained_before_usage(
            _RunFake(), out_f, drain_max_s=0.5, clock=lambda: 10.0
        )
        is True
    )
    assert fake_joins == [0.5]
