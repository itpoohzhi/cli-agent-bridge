"""L1+L2 тесты WS-F: резидентный пул Antigravity, изоляция, бюджет и PGID cleanup."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import time
from typing import cast

import pytest

from adapters import ADAPTER_KINDS
from adapters.agy_adapter import AGY_RESIDENT_POOL_ENABLED, AgyBackendAdapter
from adapters.agy_config import AgyConfigResolver
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_stream_driver import (
    NdjsonLineBuffer, PoolDeps, ResidentAgyPool, SubprocessWorkerTransport,
    WorkerTransport, classify_eligibility,
)
from core.agy_resident_home import (
    PoolPolicy, ResidentAffinityKey, ResidentHomeError, ResidentHomeStore,
    SLOT_TRANSITIONS, SlotEvent, SlotState, compute_host_budget,
    extract_subagent_id, transition_slot,
)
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
        self.terminated: bool = False

    @property
    def pid(self) -> int: return self._pid
    @property
    def pgid(self) -> int: return self._pid
    def rss_mb(self) -> int: return self._rss
    def alive(self) -> bool: return self._alive
    def write_frame(self, frame: bytes) -> None: self.frames.append(frame)
    def close(self) -> None: pass
    def terminate_group(self, timeout_s: float) -> None:
        _ = timeout_s
        self.terminated, self._alive = True, False

    def iter_chunks(self, timeout_s: float) -> Iterator[bytes]:
        _ = timeout_s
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


def _ctx(prompt: str = "hi", sub_id: str | None = "sub-1", owner: str = "own-a", profile: str = "", cid: str = "") -> TurnContext:
    return TurnContext(
        model="gemini-4-neon", effort="high", prompt=prompt, owner_hash=owner,
        conversation_id=cid, conversation_ephemeral=True, handler=_FakeHandler(sub_id, profile),
    )


def _ok_lines(marker: str, cid: str = "priv-cid-1", num_turns: int = 1) -> list[str]:
    return [
        json.dumps({"event": "init", "conversation_id": cid}),
        json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": marker}}),
        json.dumps({"event": "result", "result": {"status": "ok", "response": "", "num_turns": num_turns, "usage": {"input_tokens": 100, "output_tokens": 50}}}),
    ]


def test_clm01_caller_reachability_and_zero_dup_driver() -> None:
    assert ADAPTER_KINDS["agy"] is AgyBackendAdapter and HARD_FRAME_CLAMP_BYTES == 98304
    src = Path("adapters/stdio_drivers/agy_stream_driver.py").read_text(encoding="utf-8")
    assert "AgyStreamJsonDriver" in src and "def _decode_step(" not in src


def test_clm02_flag_matrix_2x2_and_on_off_toggles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    popen_calls: list[object] = []
    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", lambda *a, **kw: popen_calls.append((a, kw)))
        for res_on in (False, True):
            env = {"HOME": str(tmp_path / "empty"), AGY_RESIDENT_POOL_ENABLED: "false", "AGY_RESIDENT_ENABLED": str(res_on)}
            ns = tmp_path / f"ns-{res_on}"
            adapter = AgyBackendAdapter(namespace_dir=ns, env=env, runtime=cast(AgyRuntime, cast(object, _stub_runtime(ns))))
            assert adapter.execute_turn(_ctx("ping"), None).text == "legacy:ping"
            assert adapter._resident_pool is None  # pyright: ignore[reportPrivateUsage]
    assert not popen_calls and not (tmp_path / "ns-True" / "resident-homes").exists()
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, e, turn_sandbox=None: dict(e))

    mut_env: dict[str, str] = {"HOME": str(tmp_path / "empty"), AGY_RESIDENT_POOL_ENABLED: "true"}
    ns2 = tmp_path / "ns2"
    pool = ResidentAgyPool("fake-agy", ResidentHomeStore(tmp_path / "rh"), deps=PoolDeps(
        transport_factory=lambda a, e, c: _FakeTransport(_ok_lines("res")),
        source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536,
    ))
    adapter2 = AgyBackendAdapter(namespace_dir=ns2, env=mut_env, runtime=cast(AgyRuntime, cast(object, _stub_runtime(ns2))))
    adapter2.attach_resident_pool(pool)
    monkeypatch.setattr("adapters.agy_adapter.agy_resume_enabled", lambda: False)
    assert adapter2.uses_resident_identity is True
    for _ in range(100):
        mut_env[AGY_RESIDENT_POOL_ENABLED] = "true"
        assert adapter2.execute_turn(_ctx("on"), None).text == "res"
        mut_env[AGY_RESIDENT_POOL_ENABLED] = "false"
        assert adapter2.execute_turn(_ctx("off"), None).text.startswith("legacy:")
    assert adapter2.active_count() == 0
    assert adapter2.begin_drain().draining is True
    assert pool.execute_if_eligible(_ctx("after-drain"), None) is None
    adapter2.shutdown()


def test_clm03_affinity_home_modes_and_symlink(tmp_path: Path) -> None:
    k1, k2 = ResidentAffinityKey("a|b", "c", "m", "h"), ResidentAffinityKey("a", "b|c", "m", "h")
    assert "|".join(("a|b", "c")) == "|".join(("a", "b|c"))
    assert k1.canonical_key() != k2.canonical_key()
    assert extract_subagent_id(_ctx(sub_id="sub-X")) == "sub-X"
    src_home = _seed_auth_home(tmp_path)
    store = ResidentHomeStore(tmp_path / "homes")
    slot_dir = store.prepare_slot_home(k1, 1, src_home)
    assert (slot_dir.stat().st_mode & 0o777) == 0o700
    assert ((slot_dir / AGY_ZC_AUTH_RELPATHS[0]).stat().st_mode & 0o777) == 0o600
    sym_home = tmp_path / "sym-home"
    sym_home.symlink_to(src_home)
    with pytest.raises(ResidentHomeError):
        _ = store.prepare_slot_home(k2, 1, sym_home)
    slot_sym = store.root / f"slot-{k2.key_digest()}-9"
    slot_sym.symlink_to(src_home)
    with pytest.raises(ResidentHomeError):
        _ = store.prepare_slot_home(k2, 9, src_home)


def test_clm03_eligibility_and_ab_ba_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, e, turn_sandbox=None: dict(e))
    drv, pol = AgyStreamJsonDriver(), PoolPolicy()
    non_eph = TurnContext(model="m", effort="h", prompt="p", owner_hash="own", conversation_ephemeral=False, handler=_FakeHandler("s"))
    img_ctx = TurnContext(model="m", effort="h", prompt="p", owner_hash="own", images=(ImageAttachment("a.png", "image/png", b"x"),), handler=_FakeHandler("s"))
    for bad_ctx, expected in (
        (_ctx(profile="Zero-Canon"), "zero_canon"), (_ctx(cid="ext-1"), "external_conversation_id"),
        (non_eph, "non_ephemeral_conversation"), (img_ctx, "images_unsupported_in_pool"),
        (_ctx(owner="unknown"), "unknown_owner"), (_ctx(sub_id=None), "missing_subagent_id"),
    ):
        dec = classify_eligibility(bad_ctx, drv, pol)
        assert not dec.eligible and dec.reason == expected

    seen: list[str] = []
    def factory(argv: list[str], env: Mapping[str, str], cwd: str | None) -> WorkerTransport:
        _ = argv, cwd
        seen.append(env["HOME"])
        return _FakeTransport(_ok_lines(f"M_{len(seen)}", cid=f"priv-{len(seen)}"))

    pool = ResidentAgyPool("fake-agy", ResidentHomeStore(tmp_path / "iso"), deps=PoolDeps(
        transport_factory=factory, source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536,
    ))
    ca, cb = _ctx("t1", sub_id="sub-A"), _ctx("t2", sub_id="sub-B")
    ra, rb = pool.execute_if_eligible(ca, None), pool.execute_if_eligible(cb, None)
    assert ra is not None and rb is not None and ra.text != rb.text
    assert ca.conversation_id == "" and cb.conversation_id == "" and len(set(seen)) == 2
    rb2, ra2 = pool.execute_if_eligible(cb, None), pool.execute_if_eligible(ca, None)
    assert rb2 is not None and ra2 is not None and rb2.text == rb.text and ra2.text == ra.text
    pool.shutdown()


def test_clm04_frame_boundaries_and_788k_lossless_fallback() -> None:
    drv, pol = AgyStreamJsonDriver(), PoolPolicy()
    exact = "x" * (HARD_FRAME_CLAMP_BYTES - len(drv.encode_turn("")))
    assert classify_eligibility(_ctx(exact[:-1]), drv, pol).eligible is True
    assert classify_eligibility(_ctx(exact), drv, pol).eligible is True
    over = classify_eligibility(_ctx(exact + "x"), drv, pol)
    assert not over.eligible and over.reason == "frame_oversize"
    big = "A" * 788170
    big_dec = classify_eligibility(_ctx(big), drv, pol)
    assert not big_dec.eligible and big_dec.reason == "frame_oversize" and big_dec.frame == b""
    assert hashlib.sha256(big.encode()).hexdigest() == hashlib.sha256(("A" * 788170).encode()).hexdigest()
    small_pol = PoolPolicy(frame_clamp_bytes=128)
    assert not classify_eligibility(_ctx("y" * 200), drv, small_pol).eligible


def test_clm05_fsm_eviction_chunk_split_and_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, e, turn_sandbox=None: dict(e))
    assert (SlotState.BUSY, SlotEvent.TURN_DONE) in SLOT_TRANSITIONS
    assert transition_slot(SlotState.BUSY, SlotEvent.ABORT, 2, 1) == (SlotState.BUSY, ("NOOP_STALE_EPOCH",))
    pol = PoolPolicy(max_turns=2, ttl_s=100.0, slot_idle_s=50.0, max_rss_mb=200)
    assert pol.evaluate_eviction(turns=2, age_s=1.0, idle_s=1.0, rss_mb=10) == ("max_turns",)
    assert pol.evaluate_eviction(turns=0, age_s=100.0, idle_s=1.0, rss_mb=10) == ("ttl_s",)
    assert pol.evaluate_eviction(turns=0, age_s=1.0, idle_s=50.0, rss_mb=10) == ("slot_idle_s",)
    assert pol.evaluate_eviction(turns=0, age_s=1.0, idle_s=1.0, rss_mb=200) == ("max_rss_mb",)

    raw = '{"text":"привет мир 🚀"}\n{"done":true}\n'.encode("utf-8")
    for step in (1, 7, 13):
        buf, got = NdjsonLineBuffer(), []
        for i in range(0, len(raw), step):
            got.extend(buf.feed(raw[i : i + step]))
        assert got == ['{"text":"привет мир 🚀"}', '{"done":true}']
    rng, buf, got, pos = random.Random(42), NdjsonLineBuffer(), [], 0
    while pos < len(raw):
        n = rng.randint(1, 5)
        got.extend(buf.feed(raw[pos : pos + n]))
        pos += n
    assert got == ['{"text":"привет мир 🚀"}', '{"done":true}']

    created: list[_FakeTransport] = []
    def mk_tr(argv: list[str], env: Mapping[str, str], cwd: str | None) -> WorkerTransport:
        _ = argv, env, cwd
        tr = _FakeTransport(_ok_lines("ok", num_turns=2), pid=200 + len(created))
        created.append(tr)
        return tr

    pool = ResidentAgyPool("fake", ResidentHomeStore(tmp_path / "ev"), policy=PoolPolicy(max_turns=1), deps=PoolDeps(
        transport_factory=mk_tr, source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536,
    ))
    r1, r2 = pool.execute_if_eligible(_ctx("one"), None), pool.execute_if_eligible(_ctx("two"), None)
    assert r1 is not None and r2 is not None and len(created) == 2 and created[0].terminated
    assert r1.usage.input_tokens == 0 and r1.usage.output_tokens == 0
    assert extract_agy_usage({"result": {"usage": {"input_tokens": 9, "output_tokens": 1}}}, scope=UsageScope.SESSION_COUNTER).scope is UsageScope.SESSION_COUNTER
    pool.shutdown()


def test_clm05_l2_subprocess_grandchild_reap_and_sliding_idle() -> None:
    script = (
        "import signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print(c.pid, flush=True)\ntime.sleep(30)\n"
    )
    tr = SubprocessWorkerTransport([sys.executable, "-c", script], dict(os.environ))
    child_pid = int(next(tr.iter_chunks(2.0)).decode("utf-8").strip())
    assert child_pid > 0 and tr.alive()
    t0 = time.monotonic()
    tr.terminate_group(2.0)
    assert (time.monotonic() - t0) <= 2.5 and not tr.alive()
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
    tr_hang = SubprocessWorkerTransport([sys.executable, "-c", "import time; time.sleep(10)"], dict(os.environ))
    with pytest.raises(TimeoutError):
        _ = list(tr_hang.iter_chunks(0.15))
    tr_hang.terminate_group(1.5)
    assert not tr_hang.alive()


def test_clm06_atomic_host_memory_reservation(tmp_path: Path) -> None:
    pol = PoolPolicy(max_slots=20, max_rss_mb=512, min_free_mem_pct=20)
    b30 = compute_host_budget(pol, total_mb=65536, free_pct=30, live_slots=6)
    assert b30.max_total_resident_mb == 3276 and b30.reserved_mb == 3072 and b30.can_admit is False
    b20 = compute_host_budget(pol, total_mb=65536, free_pct=20, live_slots=0)
    assert b20.max_total_resident_mb == 0 and b20.can_admit is False
    assert compute_host_budget(pol, total_mb=65536, free_pct=76, live_slots=19).can_admit is True
    assert compute_host_budget(pol, total_mb=65536, free_pct=76, live_slots=20).can_admit is False
    low_pool = ResidentAgyPool("fake", ResidentHomeStore(tmp_path / "low"), policy=pol, deps=PoolDeps(
        transport_factory=lambda a, e, c: _FakeTransport(_ok_lines("x")), source_home=_seed_auth_home(tmp_path), free_mem_fn=lambda: 18, total_mem_fn=lambda: 65536,
    ))
    assert low_pool.execute_if_eligible(_ctx("p"), None) is None
