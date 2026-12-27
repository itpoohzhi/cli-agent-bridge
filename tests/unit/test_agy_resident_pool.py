"""L1+L2 тесты WS-F: резидентный пул Antigravity, изоляция, бюджет и PGID cleanup."""
from __future__ import annotations
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import threading
import time
from typing import cast
from unittest.mock import Mock
import pytest
from adapters import ADAPTER_KINDS
from adapters.agy_adapter import AGY_RESIDENT_POOL_ENABLED, AgyBackendAdapter
from adapters.agy_config import AgyConfigResolver
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_session import extract_spawn_print_timeout_s, print_timeout_budget_s
from adapters.stdio_drivers.agy_stream_driver import NdjsonLineBuffer, PoolDeps, ResidentAgyPool, SubprocessWorkerTransport, WorkerTransport, _Slot, classify_eligibility
from core.agy_resident_home import PoolPolicy, ResidentAffinityKey, ResidentHomeError, ResidentHomeStore, SLOT_TRANSITIONS, SlotEvent, SlotState, compute_host_budget, extract_subagent_id, transition_slot
from core.agy_zero_canon import AGY_ZC_AUTH_RELPATHS
from core.backend_adapter import ImageAttachment, StreamSink, TurnContext, TurnResult
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.stdio_resident.usage_extract import extract_agy_usage
from core.turn_usage import UsageScope


class _FakeHandler:
    def __init__(self, sub_id: str | None = None, profile: str = "") -> None:
        self.headers: dict[str, str] = {"X-Subagent-Id": sub_id} if sub_id else {}
        self._review_profile: str = profile
class _FakeTransport:
    def __init__(self, lines: list[str], *, rss: int = 128, pid: int = 100) -> None:
        self._lines, self._rss, self._pid, self._alive = lines, rss, pid, True
        self.frames: list[bytes] = []
        self.terminated: int = 0
        self.fail_after_write: bool = False
        self.fail_terminate: bool = False

    @property
    def pid(self) -> int: return self._pid
    @property
    def pgid(self) -> int: return self._pid
    def rss_mb(self) -> int: return self._rss
    def alive(self) -> bool: return self._alive
    def close(self) -> None: pass
    def write_frame(self, frame: bytes, *, timeout_s: float = 10.0, cancel_fn: Callable[[], bool] | None = None) -> None:
        _ = timeout_s, cancel_fn
        self.frames.append(frame)
    def terminate_group(self, timeout_s: float) -> bool:
        _ = timeout_s
        if self.fail_terminate:
            raise RuntimeError("teardown boom")
        self.terminated += 1
        self._alive = False
        return True
    def iter_chunks(self, timeout_s: float, *, cancel_fn: Callable[[], bool] | None = None) -> Iterator[bytes]:
        _ = timeout_s, cancel_fn
        if self.fail_after_write:
            raise TimeoutError("silent after write")
        for line in self._lines:
            yield (line + "\n").encode("utf-8")
@dataclass
class _StubRuntime:
    state: AgyAdapterState
    config_resolver: AgyConfigResolver
    calls: list[str] = field(default_factory=list)
    drained: int = 0
    shutdowns: int = 0
    has_injected_spawn: bool = True
    launcher_path: str = "fake-agy"

    def execute_turn(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult:
        _ = sse_writer
        self.calls.append(ctx.prompt)
        return TurnResult(state="done", rc=0, text=f"legacy:{ctx.prompt}")
    def begin_drain(self) -> tuple[int, int]:
        self.drained += 1
        return self.drained, 0
    def active_count(self) -> int: return 0
    def shutdown(self) -> None: self.shutdowns += 1
def _seed_auth_home(root: Path) -> Path:
    src = root / "real-home"
    auth = src / AGY_ZC_AUTH_RELPATHS[0]
    auth.parent.mkdir(parents=True, exist_ok=True)
    auth.write_text('{"token":"stub"}\n', encoding="utf-8")
    return src
def _stub_runtime(ns: Path) -> _StubRuntime:
    return _StubRuntime(AgyAdapterState("stub-ns", ns), AgyConfigResolver(Path("."), {}))
def _ctx(prompt: str = "hi", sub_id: str | None = "sub-1", owner: str = "own-a", profile: str = "", cwd: str = "") -> TurnContext:
    return TurnContext(model="gemini-4-neon", effort="high", prompt=prompt, owner_hash=owner, cwd=cwd, conversation_ephemeral=True, handler=_FakeHandler(sub_id, profile))
def _ok_lines(marker: str, cid: str = "priv-cid-1", num_turns: int = 1) -> list[str]:
    return [json.dumps({"event": "init", "conversation_id": cid}), json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": marker}}), json.dumps({"event": "result", "result": {"status": "ok", "response": "", "num_turns": num_turns, "usage": {"input_tokens": 100, "output_tokens": 50}}})]
def test_clm01_caller_reachability_and_zero_dup_driver() -> None:
    assert ADAPTER_KINDS["agy"] is AgyBackendAdapter and HARD_FRAME_CLAMP_BYTES == 98304
    src = Path("adapters/stdio_drivers/agy_stream_driver.py").read_text(encoding="utf-8")
    assert "AgyStreamJsonDriver" in src and "def _decode_step(" not in src
def test_clm02_flag_matrix_drain_barrier_and_off_retire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    popen_calls: list[object] = []
    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", lambda *a, **kw: popen_calls.append((a, kw)))
        for res_on in (False, True):
            env = {"HOME": str(tmp_path / "empty"), AGY_RESIDENT_POOL_ENABLED: "false", "AGY_RESIDENT_ENABLED": str(res_on)}
            ns = tmp_path / f"ns-{res_on}"
            adapter = AgyBackendAdapter(namespace_dir=ns, env=env, runtime=cast(AgyRuntime, cast(object, _stub_runtime(ns))))
            assert adapter.execute_turn(_ctx("ping"), None).text == "legacy:ping"
            assert adapter._resident_pool is None
    assert not popen_calls and not (tmp_path / "ns-True" / "resident-homes").exists()
    ns_drain = tmp_path / "ns-drain"
    ad_drain = AgyBackendAdapter(namespace_dir=ns_drain, env={"HOME": str(tmp_path / "e"), AGY_RESIDENT_POOL_ENABLED: "true"}, runtime=cast(AgyRuntime, cast(object, _stub_runtime(ns_drain))))
    ad_drain.begin_drain()
    assert ad_drain.execute_turn(_ctx("after-drain"), None).text == "legacy:after-drain"
    assert ad_drain._resident_pool is None
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, e, turn_sandbox=None: dict(e))
    monkeypatch.setattr("adapters.agy_adapter.agy_resume_enabled", lambda: False)
    mut_env: dict[str, str] = {"HOME": str(tmp_path / "empty"), AGY_RESIDENT_POOL_ENABLED: "true"}
    ns2, created = tmp_path / "ns2", list[_FakeTransport]()
    def mk(a: list[str], e: Mapping[str, str], c: str | None) -> WorkerTransport:
        _ = a, e, c
        tr = _FakeTransport(_ok_lines("res"))
        created.append(tr)
        return tr
    pool = ResidentAgyPool("fake-agy", ResidentHomeStore(tmp_path / "rh"), deps=PoolDeps(transport_factory=mk, source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536))
    adapter2 = AgyBackendAdapter(namespace_dir=ns2, env=mut_env, runtime=cast(AgyRuntime, cast(object, _stub_runtime(ns2))))
    adapter2.attach_resident_pool(pool)
    assert adapter2.uses_resident_identity is True and adapter2.execute_turn(_ctx("on"), None).text == "res"
    mut_env[AGY_RESIDENT_POOL_ENABLED] = "false"
    assert adapter2.execute_turn(_ctx("off"), None).text == "legacy:off" and created[-1].terminated == 1
    assert pool.set_enabled(True) == 0 and adapter2.begin_drain().draining is True and pool.execute_if_eligible(_ctx("d"), None) is None
    busy_pool = ResidentAgyPool("f", ResidentHomeStore(tmp_path / "bp"), deps=PoolDeps(transport_factory=mk, source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536))
    def off_sink(kind: str, val: str) -> bool:
        _ = kind, val
        return busy_pool.set_enabled(False) == 0
    b_res = busy_pool.execute_if_eligible(_ctx("busy"), off_sink)
    assert b_res is not None and b_res.state == "done" and b_res.rc == 0 and created[-1].terminated == 1 and not busy_pool._slots
    adapter2.shutdown()
def test_clm03_affinity_home_fresh_nonce_and_symlink(tmp_path: Path) -> None:
    k1, k2 = ResidentAffinityKey("a|b", "c", "m", "h"), ResidentAffinityKey("a", "b|c", "m", "h")
    assert "|".join(("a|b", "c")) == "|".join(("a", "b|c")) and k1.canonical_key() != k2.canonical_key()
    assert extract_subagent_id(_ctx(sub_id="sub-X")) == "sub-X"
    src_home, store = _seed_auth_home(tmp_path), ResidentHomeStore(tmp_path / "homes")
    d1, d2 = store.prepare_slot_home(k1, 1, src_home), store.prepare_slot_home(k1, 1, src_home)
    assert d1 != d2 and (d1.stat().st_mode & 0o777) == 0o700
    assert ((d1 / AGY_ZC_AUTH_RELPATHS[0]).stat().st_mode & 0o777) == 0o600
    sym_home = tmp_path / "sym-home"
    sym_home.symlink_to(src_home)
    with pytest.raises(ResidentHomeError):
        _ = store.prepare_slot_home(k2, 1, sym_home)
    with pytest.raises(ResidentHomeError):
        store.remove_slot_home(tmp_path / "outside")
def test_clm03_eligibility_cwd_sweep_and_no_post_write_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, e, turn_sandbox=None: dict(e))
    drv, pol = AgyStreamJsonDriver(), PoolPolicy()
    for bad_ctx, exp in (
        (_ctx(profile="Zero-Canon"), "zero_canon"), (_ctx(owner="unknown"), "unknown_owner"), (_ctx(sub_id=None), "missing_affinity_key"),
        (TurnContext(model="m", effort="h", prompt="p", owner_hash="own", conversation_id="ext", handler=_FakeHandler("s")), "external_conversation_id"),
        (TurnContext(model="m", effort="h", prompt="p", owner_hash="own", images=(ImageAttachment("a.png", "image/png", b"x"),), handler=_FakeHandler("s")), "images_unsupported_in_pool"),
    ):
        dec = classify_eligibility(bad_ctx, drv, pol)
        assert not dec.eligible and dec.reason == exp
    seen_env, now = list[dict[str, str]](), [0.0]
    def factory(argv: list[str], env: Mapping[str, str], cwd: str | None) -> WorkerTransport:
        _ = argv, cwd
        seen_env.append(dict(env))
        return _FakeTransport(_ok_lines(f"M_{len(seen_env)}"))
    pool = ResidentAgyPool("fake-agy", ResidentHomeStore(tmp_path / "iso"), policy=PoolPolicy(slot_idle_s=10.0), deps=PoolDeps(transport_factory=factory, source_home=_seed_auth_home(tmp_path), clock=lambda: now[0], free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536))
    assert pool.execute_if_eligible(_ctx("t1", sub_id="A", cwd="/w1"), None) is not None and seen_env[-1]["XDG_CONFIG_HOME"].startswith(seen_env[-1]["HOME"])
    assert pool.execute_if_eligible(_ctx("t2", sub_id="A", cwd="/w2"), None) is not None and len(seen_env) == 2
    assert pool.execute_if_eligible(TurnContext(model="gemini-4-neon", effort="high", prompt="t2", owner_hash="own-a", cwd="/w2", fwd_env={"K": "V"}, handler=_FakeHandler("A")), None) is not None and len(seen_env) == 3 and len(pool._slots) == 1
    now[0] = 20.0
    assert pool.execute_if_eligible(_ctx("t3", sub_id="B", cwd="/w1"), None) is not None and len(pool._slots) == 1
    pool.shutdown()
    def mk_fail(a: list[str], e: Mapping[str, str], c: str | None) -> WorkerTransport:
        _ = a, e, c
        tr = _FakeTransport([])
        tr.fail_after_write, tr.fail_terminate = True, True
        return tr
    rt, ns = _stub_runtime(tmp_path / "ns-fail"), tmp_path / "ns-fail"
    ad = AgyBackendAdapter(namespace_dir=ns, env={"HOME": str(tmp_path / "e"), AGY_RESIDENT_POOL_ENABLED: "true"}, runtime=cast(AgyRuntime, cast(object, rt)))
    ad.attach_resident_pool(ResidentAgyPool("f", ResidentHomeStore(tmp_path / "fp"), deps=PoolDeps(transport_factory=mk_fail, source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536)))
    assert ad.execute_turn(_ctx("no-replay"), None).state == "error" and rt.calls == []
    ad.shutdown()
def test_clm04_frame_boundaries_and_788k_legacy_delivery(tmp_path: Path) -> None:
    drv, pol = AgyStreamJsonDriver(), PoolPolicy()
    exact = "x" * (HARD_FRAME_CLAMP_BYTES - len(drv.encode_turn("")))
    assert classify_eligibility(_ctx(exact[:-1]), drv, pol).eligible is True
    assert classify_eligibility(_ctx(exact), drv, pol).eligible is True
    assert classify_eligibility(_ctx(exact + "x"), drv, pol).reason == "frame_oversize"
    assert not classify_eligibility(_ctx("y" * 200), drv, PoolPolicy(frame_clamp_bytes=128)).eligible
    big, ns = "A" * 788170, tmp_path / "ns-big"
    rt = _stub_runtime(ns)
    ad = AgyBackendAdapter(namespace_dir=ns, env={"HOME": str(tmp_path / "e"), AGY_RESIDENT_POOL_ENABLED: "true"}, runtime=cast(AgyRuntime, cast(object, rt)))
    assert ad.execute_turn(_ctx(big), None).text == f"legacy:{big}" and rt.calls == [big]
    ad.shutdown()
def test_clm05_fsm_eviction_chunk_split_and_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, e, turn_sandbox=None: dict(e))
    assert (SlotState.BUSY, SlotEvent.TURN_DONE) in SLOT_TRANSITIONS
    assert transition_slot(SlotState.BUSY, SlotEvent.ABORT, 2, 1) == (SlotState.BUSY, ("NOOP_STALE_EPOCH",))
    pol = PoolPolicy(max_turns=2, ttl_s=100.0, slot_idle_s=50.0, max_rss_mb=200)
    assert pol.evaluate_eviction(turns=2, age_s=1.0, idle_s=1.0, rss_mb=10) == ("max_turns",)
    assert pol.evaluate_eviction(turns=0, age_s=100.0, idle_s=1.0, rss_mb=10) == ("ttl_s",)
    assert pol.evaluate_eviction(turns=0, age_s=1.0, idle_s=50.0, rss_mb=10) == ("slot_idle_s",)
    assert pol.evaluate_eviction(turns=0, age_s=1.0, idle_s=1.0, rss_mb=200) == ("max_rss_mb",)
    with pytest.raises(ValueError, match="ndjson_line_too_large"):
        _ = NdjsonLineBuffer(max_line_bytes=1024).feed(b"a" * 2048)
    with pytest.raises(ValueError, match="ndjson_line_too_large"):
        b_edge = NdjsonLineBuffer(max_line_bytes=1024)
        _ = b_edge.feed(b"a" * 1024)
        _ = b_edge.feed(b"b\n")
    raw = '{"text":"привет мир 🚀"}\n{"done":true}\n'.encode("utf-8")
    for step in (1, 7, 13):
        buf, got = NdjsonLineBuffer(), list[str]()
        for i in range(0, len(raw), step):
            got.extend(buf.feed(raw[i : i + step]))
        assert got == ['{"text":"привет мир 🚀"}', '{"done":true}']
    rng, buf, got, pos = random.Random(42), NdjsonLineBuffer(), list[str](), 0
    while pos < len(raw):
        n = rng.randint(1, 5)
        got.extend(buf.feed(raw[pos : pos + n]))
        pos += n
    assert got == ['{"text":"привет мир 🚀"}', '{"done":true}']
    assert extract_agy_usage({"result": {"usage": {"input_tokens": 9, "output_tokens": 1}}}, scope=UsageScope.SESSION_COUNTER).scope is UsageScope.SESSION_COUNTER
def test_clm05_l2_stderr_backpressure_grandchild_and_cancel() -> None:
    noisy = "import sys; sys.stderr.write('E' * 200000); sys.stderr.flush(); print('OK', flush=True)"
    tr_err = SubprocessWorkerTransport([sys.executable, "-c", noisy], dict(os.environ))
    assert b"OK" in b"".join(tr_err.iter_chunks(2.0)) and tr_err.terminate_group(1.5)
    script = "import signal,subprocess,sys,time; signal.signal(signal.SIGTERM,lambda *_:sys.exit(143)); c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); print(c.pid,flush=True); time.sleep(30)"
    tr = SubprocessWorkerTransport([sys.executable, "-c", script], dict(os.environ))
    child_pid = int(next(tr.iter_chunks(2.0)).decode("utf-8").strip())
    assert tr.terminate_group(2.0) and not tr.alive()
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
    ev = threading.Event()
    tr_cancel = SubprocessWorkerTransport([sys.executable, "-c", "import time; time.sleep(10)"], dict(os.environ))
    threading.Timer(0.15, ev.set).start()
    t0 = time.monotonic()
    with pytest.raises(InterruptedError):
        _ = list(tr_cancel.iter_chunks(5.0, cancel_fn=ev.is_set))
    assert (time.monotonic() - t0) < 1.5 and tr_cancel.terminate_group(1.5)
    tr_race = SubprocessWorkerTransport([sys.executable, "-c", "import time; time.sleep(10)"], dict(os.environ))
    threading.Timer(0.1, tr_race.close).start()
    assert list(tr_race.iter_chunks(2.0)) == [] and tr_race.terminate_group(1.5)
    calls, spawned, real_sb, real_getpgid = [0], list[int](), os.set_blocking, os.getpgid
    def boom_sb(fd: int, blk: bool) -> None:
        calls[0] += 1
        if calls[0] == 2:
            raise OSError("boom")
        real_sb(fd, blk)
    def capture_getpgid(pid: int) -> int:
        spawned.append(pid)
        return real_getpgid(pid)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "set_blocking", boom_sb)
        mp.setattr(os, "getpgid", capture_getpgid)
        with pytest.raises(OSError, match="boom"):
            _ = SubprocessWorkerTransport([sys.executable, "-c", "import time; time.sleep(10)"], dict(os.environ))
    assert spawned and pytest.raises(ProcessLookupError, os.kill, spawned[0], 0)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "set_blocking", lambda _fd, _b: (_ for _ in ()).throw(OSError("boom")))
        mp.setattr(SubprocessWorkerTransport, "terminate_group", lambda _self, _t: False)
        with pytest.raises(RuntimeError, match="worker_init_reap_failed"):
            _ = SubprocessWorkerTransport([sys.executable, "-c", "pass"], dict(os.environ))
def test_clm06_atomic_host_memory_reservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, env: dict(env))
    pol = PoolPolicy(max_slots=20, max_rss_mb=512, min_free_mem_pct=20)
    b30 = compute_host_budget(pol, total_mb=65536, free_pct=30, live_slots=6)
    assert b30.max_total_resident_mb == 3276 and b30.reserved_mb == 3072 and b30.can_admit is False
    assert compute_host_budget(pol, total_mb=65536, free_pct=20, live_slots=0).can_admit is False
    assert compute_host_budget(pol, total_mb=65536, free_pct=76, live_slots=19).can_admit is True
    assert compute_host_budget(pol, total_mb=65536, free_pct=76, live_slots=20).can_admit is False
    low_pool = ResidentAgyPool("fake", ResidentHomeStore(tmp_path / "low"), policy=pol, deps=PoolDeps(transport_factory=lambda a, e, c: _FakeTransport(_ok_lines("x")), source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 18, total_mem_fn=lambda: 65536))
    assert low_pool.execute_if_eligible(_ctx("p"), None) is None
    rh_init = tmp_path / "rh-init"
    def fail_reap(a: list[str], e: Mapping[str, str], c: str | None) -> WorkerTransport:
        _ = a, e, c
        raise RuntimeError("worker_init_reap_failed pgid=999")
    init_pool = ResidentAgyPool("f", ResidentHomeStore(rh_init), policy=pol, deps=PoolDeps(transport_factory=fail_reap, source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536))
    assert init_pool.execute_if_eligible(_ctx("init-fail"), None) is None and init_pool.has_unreaped() and any(rh_init.iterdir())
    delivered, fp = list[str](), ResidentAgyPool("f", ResidentHomeStore(tmp_path / "rh-f"), policy=pol, deps=PoolDeps(transport_factory=lambda a, e, c: _FakeTransport(_ok_lines("stale")), source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536))
    def late_sink(kind: str, val: str) -> bool:
        _ = kind
        delivered.append(val)
        return True
    orig_owns = fp._owns_slot
    flips = [0]
    def flip_owns(slot: _Slot, epoch: int) -> bool:
        flips[0] += 1
        return flips[0] <= 3 and orig_owns(slot, epoch)
    monkeypatch.setattr(fp, "_owns_slot", flip_owns)
    fenced = fp.execute_if_eligible(_ctx("fenced"), late_sink)
    assert fenced is not None and fenced.state == "error" and delivered == []


def test_create_slot_passes_safety_cap_as_print_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from typing import NoReturn
    from unittest.mock import Mock

    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, e, turn_sandbox=None: dict(e))
    captured: list[list[str]] = []

    def transport_factory(argv: list[str], _env: Mapping[str, str], _cwd: str | None) -> NoReturn:
        captured.append(list(argv))
        # Аргументы уже сохранены, запускать процесс для этой проверки не нужно.
        raise OSError("worker launch intercepted")

    for index, (cap, expected) in enumerate(
        (
            (None, "3600s"),
            (1200.0, "3600s"),
            (7200.0, "7200s"),
            (0.0, "3600s"),
            (float("inf"), "3600s"),
            (True, "3600s"),
            (10**400, "3600s"),
            (100000.0, "86400s"),
        ),
        start=1,
    ):
        subagent_id = f"coder-{index}"
        case_dir = tmp_path / subagent_id
        case_dir.mkdir()
        ctx = _ctx(sub_id=subagent_id)
        if cap is not None:
            ctx = replace(ctx, safety_cap_s=cap)  # type: ignore[arg-type]
        home_store = Mock(spec=ResidentHomeStore)
        home_store.prepare_slot_home.return_value = case_dir
        pool = ResidentAgyPool(
            "agy",
            home_store,
            deps=PoolDeps(
                transport_factory=transport_factory,
                free_mem_fn=lambda: 100,
                total_mem_fn=lambda: 65536,
                source_home=case_dir,
            ),
        )
        assert pool.execute_if_eligible(ctx, None) is None
        assert len(captured) == 1, subagent_id
        argv = captured.pop()
        assert argv.count("--print-timeout") == 1, subagent_id
        assert argv[argv.index("--print-timeout") + 1] == expected, subagent_id


_FALLBACK_CASES: tuple[tuple[object, object, float], ...] = (
    (10**400, 10**400, 3600.0),
    (10**400, 3600.0, 3600.0),
    (1200.0, 10**400, 3600.0),
    (None, 10**400, 3600.0),
    (float("nan"), 3600.0, 3600.0),
    (100000.0, 3600.0, 86400.0),
    (3600.1, 3600.0, 3600.1),
    (7200.0, 3600.0, 7200.0),
    (7200.0, "bad", 7200.0),
    (None, 0.25, 1.0),
    (None, True, 3600.0),
    (None, float("inf"), 3600.0),
    (None, -5.0, 3600.0),
    (None, "7200", 7200.0),
)

_INVALID_ARGV_CASES: tuple[tuple[str, ...], ...] = (
    ("agy", "--input-format", "stream-json"),
    ("agy", "--print-timeout", "0s"),
    ("agy", "--print-timeout", "1200s"),
    ("agy", "--print-timeout=3600s"),
    ("agy", "--print-timeout", "3600s", "--print-timeout", "3600s"),
    ("agy", "--", "--print-timeout", "3600s"),
)


@pytest.mark.parametrize(("raw", "fallback", "expected"), _FALLBACK_CASES)
def test_print_timeout_budget_normalizes_fallback_first(
    monkeypatch: pytest.MonkeyPatch, raw: object, fallback: object, expected: float
) -> None:
    monkeypatch.setenv("AGY_RESIDENT_TTL_S", "9999")
    ctx = replace(_ctx(), safety_cap_s=raw)  # type: ignore[arg-type]
    assert print_timeout_budget_s(ctx, cast(float, fallback)) == expected


@pytest.mark.parametrize("bad_argv", _INVALID_ARGV_CASES)
def test_create_slot_rejects_invalid_spawn_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bad_argv: tuple[str, ...],
) -> None:
    caplog.set_level("INFO")
    monkeypatch.setattr(AgyStreamJsonDriver, "build_argv", lambda self, base, opts: list(bad_argv))
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, e, turn_sandbox=None: dict(e))
    case_dir = tmp_path / "slot"
    case_dir.mkdir()
    home_store = Mock(spec=ResidentHomeStore)
    home_store.prepare_slot_home.return_value = case_dir
    transport_factory = Mock()
    pool = ResidentAgyPool(
        "agy",
        home_store,
        deps=PoolDeps(
            transport_factory=transport_factory,
            free_mem_fn=lambda: 100,
            total_mem_fn=lambda: 65536,
            source_home=case_dir,
        ),
    )
    assert pool.execute_if_eligible(_ctx(sub_id="coder-bad"), None) is None
    transport_factory.assert_not_called()
    home_store.remove_slot_home.assert_called_once_with(case_dir)
    assert not pool._slots
    assert "action=fallback reason=slot_unavailable" in caplog.text


def test_extract_spawn_print_timeout_s_direct() -> None:
    assert extract_spawn_print_timeout_s(["agy", "--print-timeout", "3600s"], 3600) == 3600
    assert extract_spawn_print_timeout_s(["agy", "--print-timeout", "3600s"], True) is None
    assert extract_spawn_print_timeout_s(["agy", "--print-timeout", "0s"], 0) is None
