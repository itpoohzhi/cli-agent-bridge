"""Docker-slot turn runtime and persistent-pool invalidation tests."""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import inspect
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_BRIDGE = _ROOT / "bridges" / "agy-bridge"
_STEP = [0]
for _p in (_BRIDGE, _BRIDGE / "docker_launcher"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _mod(*names: str) -> Any:
    for name in names:
        with contextlib.suppress(ImportError):
            return importlib.import_module(name)
    msg = f"missing modules: {names}"
    raise ImportError(msg)


dsr = _mod("agy_runtime.docker_slot_runtime")
adapter = _mod("agy_runtime.persistent_worker_adapter")
support = _mod("agy_runtime.persistent_pool_support")
wcfg = _mod("agy_runtime.persistent_worker_config")


def _match(name: str, values: dict[str, Any]) -> Any:
    if name in values:
        return values[name]
    nt = name.split("_")
    hits = []
    for key, val in values.items():
        kt = key.split("_")
        n = min(len(nt), len(kt))
        if nt[-n:] == kt[-n:] or nt[:n] == kt[:n]:
            hits.append((len(kt), val))
    return max(hits, key=lambda h: h[0])[1] if hits else None


def _default(name: str, ann: Any) -> Any:
    text = str(ann)
    kinds = {"bool": "disable" not in name, "int": 4, "float": 1.0, "str": ""}
    for key, val in kinds.items():
        if key in text and "None" not in text:
            return val
    return None


def _fill(target: Any, values: dict[str, Any]) -> Any:
    if dataclasses.is_dataclass(target):
        spec = [(f.name, f.type, f.default is f.default_factory is dataclasses.MISSING)
                for f in dataclasses.fields(target)]
    else:
        spec = [(n, p.annotation, p.default is p.empty)
                for n, p in inspect.signature(target).parameters.items()
                if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    kwargs: dict[str, Any] = {}
    mod = sys.modules.get(getattr(target, "__module__", ""), None)
    for name, ann, required in spec:
        cls = getattr(mod, str(ann).split("|")[0].strip().strip("'\""), None)
        if isinstance(cls, type) and dataclasses.is_dataclass(cls):
            kwargs[name] = _fill(cls, values)
            continue
        got = _match(name, values)
        if got is None and required:
            got = _default(name, ann)
        if got is not None:
            text = str(ann)
            if isinstance(got, Path) and "str" in text and "Path" not in text:
                got = str(got)
            elif isinstance(got, str) and "Path" in text:
                got = Path(got)
            kwargs[name] = got
    return target(**kwargs)


def _pick(obj: Any, *names: str) -> Any:
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return None


def _runtime_env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    launch = home / ".config" / "agy-launch"
    bridge = tmp_path / "bridge"
    (launch / "docker-slots").mkdir(parents=True)
    (bridge / "workspace" / "sandbox").mkdir(parents=True)
    for name in ("conversations", "brain"):
        (home / ".gemini" / "antigravity-cli" / name).mkdir(parents=True)
    return {
        "HOME": str(home), "AGY_REAL_HOME": str(home),
        "AGY_BRIDGE_ROOT": str(bridge), "AGY_LAUNCH_ROOT": str(launch),
        "AGY_WORKSPACE": str(bridge / "workspace"),
        "AGY_DOCKER_IMAGE": "test-img:1", "AGY_DOCKER_MODE": "auto",
    }


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    return _runtime_env(tmp_path)


def _provision(env: dict[str, str], slot: str, gen: int) -> None:
    root = Path(env["AGY_LAUNCH_ROOT"]) / "docker-slots" / slot
    base = root / ".gemini" / "antigravity-cli"
    for name in ("conversations", "brain"):
        (base / name).mkdir(parents=True, exist_ok=True)
    tok = root / ".gemini" / "jetski-standalone-oauth-token"
    marks = (tok, root / ".slot-generation", root / "token.json")
    for path in marks:
        path.write_text(f"{gen}\n", encoding="utf-8")
    tok.chmod(0o600)
    root.chmod(0o700)


def _select(env: dict[str, str], raw: str) -> Path:
    path = Path(env["AGY_LAUNCH_ROOT"]) / "cli-slot"
    tmp = path.with_name(f".cli-slot.{os.getpid()}.tmp")
    tmp.write_text(raw, encoding="utf-8")
    _STEP[0] += 1
    stamp = time.time_ns() + _STEP[0] * 1_000_000
    os.utime(tmp, ns=(stamp, stamp))
    os.replace(tmp, path)
    return path


def _values(env: dict[str, str], script: str, cwd: Path) -> dict[str, Any]:
    launcher = Path(env["AGY_LAUNCH_ROOT"]) / script
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o700)
    base = Path(env["AGY_REAL_HOME"]) / ".gemini" / "antigravity-cli"
    return {
        "launcher_path": str(launcher), "env": env, "cwd": cwd,
        "work_dir": str(cwd), "home": Path(env["AGY_REAL_HOME"]),
        "workspace": Path(env["AGY_WORKSPACE"]), "conv_dir": base / "conversations",
        "brain_dir": base / "brain", "add_dirs": [],
    }


def test_host_dirs(env: dict[str, str]) -> None:
    """Host launcher, off and empty slot keep host dirs + checkpoint."""
    _provision(env, "slotA", 1)
    ws = Path(env["AGY_WORKSPACE"]).resolve()
    base = Path(env["AGY_REAL_HOME"]).resolve() / ".gemini/antigravity-cli"
    cases = (("agy-cli.sh", "slotA"), ("agy-docker-dispatch.sh", "off"))
    cases += (("agy-docker-dispatch.sh", ""),)
    for script, raw in cases:
        _select(env, raw)
        ctx = _fill(dsr.resolve_turn_runtime, _values(env, script, ws))
        assert _pick(ctx, "allow_host_checkpoint") is True
        assert Path(_pick(ctx, "conv_dir")).resolve() == base / "conversations"
        assert Path(_pick(ctx, "brain_dir")).resolve() == base / "brain"
        extra = _pick(ctx, "extra_env") or {}
        if script == "agy-docker-dispatch.sh":
            assert "AGY_DOCKER_EXPECTED_ID" in extra
        else:
            assert extra == {}


def test_docker_dirs(env: dict[str, str]) -> None:
    """Docker slot scopes both dirs, sandboxes cwd, exports expected id."""
    _provision(env, "slotA", 1)
    _select(env, "slotA")
    ws = Path(env["AGY_WORKSPACE"]).resolve()
    zc = ws / "runtime" / "agy-zc-static-cwd"
    zc.mkdir(parents=True, exist_ok=True)
    base = Path(env["AGY_LAUNCH_ROOT"]).resolve() / "docker-slots/slotA"
    base = base / ".gemini/antigravity-cli"
    for cwd in (ws, zc):
        vals = _values(env, "agy-docker-dispatch.sh", cwd)
        ctx = _fill(dsr.resolve_turn_runtime, vals)
        assert _pick(ctx, "allow_host_checkpoint") is False
        assert Path(_pick(ctx, "conv_dir")).resolve() == base / "conversations"
        assert Path(_pick(ctx, "brain_dir")).resolve() == base / "brain"
        assert "AGY_DOCKER_EXPECTED_ID" in (_pick(ctx, "extra_env", "env") or {})
        eff = Path(_pick(ctx, "effective_cwd", "cwd")).resolve()
        if cwd == ws:
            assert eff == (ws / "sandbox").resolve()
        else:
            assert eff == zc.resolve()


def test_resolve_turn_runtime_uses_runtime_state_reader_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_RUNTIME_STATE_ENABLED", "1")
    values = {**_runtime_env(tmp_path), "BRIDGE_RUNTIME_STATE_ENABLED": "1"}
    _provision(values, "slotA", 1)
    _select(values, "slotA")
    ctx = _fill(dsr.resolve_turn_runtime, _values(values, "agy-docker-dispatch.sh", _ROOT))
    conv, brain = Path(ctx.conv_dir), Path(ctx.brain_dir)
    assert conv.name == "conversations" and brain.name == "brain"
    assert conv.parent == brain.parent
    assert ("runtime-state", "v1") in tuple(zip(conv.parts, conv.parts[1:]))
    assert ctx.extra_env["AGY_DOCKER_RUNTIME_SCOPE"]


def test_server_extra_env_cannot_override_expected_id(env: dict[str, str]) -> None:
    """Caller extra_env can never wipe the pinned digest (P2-F-002)."""
    _provision(env, "slotA", 1)
    _select(env, "slotA")
    ws = Path(env["AGY_WORKSPACE"]).resolve()
    rt = _fill(dsr.resolve_turn_runtime, _values(env, "agy-docker-dispatch.sh", ws))
    extra = _pick(rt, "extra_env") or {}
    pinned = extra["AGY_DOCKER_EXPECTED_ID"]
    assert pinned
    caller = {"AGY_DOCKER_EXPECTED_ID": "", "AGY_CALLER_FLAG": "1"}
    merged = {**(dict(caller) if caller else {}), **extra}
    assert merged["AGY_DOCKER_EXPECTED_ID"] == pinned
    assert merged["AGY_CALLER_FLAG"] == "1"
    src = (_BRIDGE / "server.py").read_text(encoding="utf-8")
    flat = " ".join(src[src.index("resolve_turn_runtime") :].split())
    hit = re.search(r"\*\*\s*\w+\.extra_env", flat)
    assert hit is not None, "server.py must spread runtime extra_env"
    head = flat[max(0, hit.start() - 240) : hit.start()]
    assert re.search(r"\*\*\s*\(?\s*(dict\(\s*)?extra_env\b", head)


def test_scope_session_profile(env: dict[str, str]) -> None:
    """Atomic slot switches yield distinct scoped session profiles."""
    profile = Path(env["AGY_BRIDGE_ROOT"]) / "state" / "session.json"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}\n", encoding="utf-8")
    ws = Path(env["AGY_WORKSPACE"]).resolve()
    seen: list[str] = []
    inodes: list[int] = []
    for gen, raw in enumerate(("slotA", "slotB", "off", "slotA"), start=1):
        if raw != "off":
            _provision(env, raw, gen)
        inodes.append(_select(env, raw).stat().st_ino)
        vals = _values(env, "agy-docker-dispatch.sh", ws)
        vals.update(profile_path=profile, profile=profile, session_profile=profile)
        seen.append(str(_fill(dsr.scope_session_profile, vals)))
    assert inodes[0] != inodes[3]
    assert len(set(seen)) == 4


@pytest.fixture
def pools(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    created: list[Any] = []
    def build(cfg: Any) -> Any:
        pool = MagicMock(name=str(getattr(cfg, "docker_slot_sig", "pool")))
        created.append(pool)
        return pool
    monkeypatch.setattr(adapter, "build_pool", build, raising=False)
    monkeypatch.setattr(support, "build_pool", build, raising=False)
    return created


def test_pool_slot_switch(env: dict[str, str], pools: list[Any]) -> None:
    """Slot switch kills idle pools but detaches pools with live leases."""
    cls = wcfg.PersistentWorkerSettings
    base = {"env": env, "enabled": True}
    cfg_a = _fill(cls, {**base, "docker_slot_sig": "docker:slotA:1:0"})
    cfg_b = _fill(cls, {**base, "docker_slot_sig": "docker:slotB:2:0"})
    assert support.pool_sig_of(cfg_a) != support.pool_sig_of(cfg_b)
    pool = adapter.AgyPersistentWorkerPool()
    pa = pool._ensure_pool(cfg_a)
    assert pa is not None
    pool._record_cid_locked("cid-1", "chat-1", 4)
    assert pool._cid_to_chat_key
    assert isinstance(pool.health_snapshot(enabled=True, cfg=cfg_b), dict)
    for _ in range(50):
        if pa.shutdown.called:
            break
        time.sleep(0.01)
    assert pa.shutdown.called
    assert pa in pools
    assert not pool._cid_to_chat_key
    busy = adapter.AgyPersistentWorkerPool()
    pb = busy._ensure_pool(cfg_a)
    assert pb is not None
    busy._pool_active[id(pb)] = 1
    fresh = busy._ensure_pool(cfg_b)
    assert fresh is not None and fresh is not pb
    det = busy._detached_pools
    items = list(det.values()) if isinstance(det, dict) else list(det)
    assert any(x is pb for x in items) or id(pb) in det
    assert not pb.shutdown.called
    busy._pool_active[id(pb)] = 0
    busy.shutdown()
