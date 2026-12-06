"""Policy gates, slot safety and audited host fallback (fully isolated homes)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from docker_launcher.agy_docker import audit, dispatch, policy, selection
from docker_launcher.agy_docker.contracts import (
    AuditWriteError,
    DecisionKind,
    FallbackReason,
    load_docker_config,
)

SLOT = "slot-a"
TOKEN_NAME = "jetski-standalone-oauth-token"
TOKEN = Path(".gemini") / TOKEN_NAME


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def _git_init(repo: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


def _make_slot(slot: Path) -> Path:
    _mkdir(slot.parent)
    _mkdir(slot)
    _mkdir(slot / ".gemini")
    token = slot / TOKEN
    token.write_text("SLOT-SECRET\n")
    token.chmod(0o600)
    return slot


def _slot_dirs(cfg: object, root: Path, home: Path, bridge: Path, launch: Path) -> list[Path]:
    bases = [bridge, launch, home, root, home / ".gemini", home / ".config/agy-launch"]
    out = [b / "docker-slots" / SLOT for b in bases]
    out += [bridge / "slots" / SLOT, launch / "slots" / SLOT]
    fields = getattr(cfg, "__dataclass_fields__", {})
    out += [v if v.name == SLOT else v / SLOT for n in fields
            for v in [getattr(cfg, n)] if isinstance(v, Path) and "slots" in n]
    return out


def _setup_env(tmp_path: Path) -> dict[str, str]:
    root = tmp_path.resolve()
    home, bridge, launch = (_mkdir(root / n) for n in ("home", "bridge", "launch"))
    _mkdir(bridge / "workspace")
    for rel in ("Desktop", ".gemini"):
        _mkdir(home / rel)
        (home / rel / TOKEN_NAME).write_text("HOST-SECRET\n")
        (home / rel / TOKEN_NAME).chmod(0o600)
    host_cli = root / "host-cli"
    host_cli.write_text("#!/bin/sh\nexit 0\n")
    host_cli.chmod(0o700)
    env = {"HOME": str(home), "AGY_REAL_HOME": str(home)}
    env["AGY_BRIDGE_ROOT"] = str(bridge)
    env["AGY_LAUNCH_ROOT"] = str(launch)
    env["AGY_HOST_CLI"] = str(host_cli)
    env["AGY_DOCKER_IMAGE"] = "test-img:1"
    for base in (launch, bridge, home / ".config/agy-launch"):
        _mkdir(base)
        (base / "cli-slot").write_text(SLOT + "\n")
        (base / "image-id").write_text("test-img:1\n")
    cfg = load_docker_config(env)
    for slot in _slot_dirs(cfg, root, home, bridge, launch):
        _make_slot(slot)
    snap = selection.read_slot_snapshot(cfg)
    if snap.slot_dir is not None:
        _make_slot(snap.slot_dir)
    return env


def _workspace(cfg: object, env: dict[str, str]) -> Path:
    vals = [getattr(cfg, n) for n in getattr(cfg, "__dataclass_fields__", {})]
    hits = [v for v in vals if isinstance(v, Path) and v.name == "workspace"]
    return hits[0].resolve() if hits else Path(env["AGY_BRIDGE_ROOT"]) / "workspace"


def _write_cli_slot(env: dict[str, str], text: str | None) -> None:
    bases = [Path(env[k]) for k in ("AGY_LAUNCH_ROOT", "AGY_BRIDGE_ROOT")]
    bases.append(Path(env["AGY_REAL_HOME"]) / ".config/agy-launch")
    for base in bases:
        if text is None:
            (base / "cli-slot").unlink(missing_ok=True)
        else:
            (base / "cli-slot").write_text(text)


def _zc_hits(ws: Path) -> list[Path]:
    rt = ws / "runtime"
    return [rt / "agy-zc-static-cwd", rt / "agy-zc-cwd/turn-1", rt / "agy-zc-cwd/turn-2"]


@pytest.mark.parametrize("index", [0, -1])
def test_zc_cwd_is_readonly_docker(tmp_path: Path, index: int) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    cwd = _mkdir(_zc_hits(_workspace(cfg, env))[index])
    dec = policy.evaluate_policy(cfg, cwd, [])
    assert dec.kind is DecisionKind.DOCKER
    assert [(m.source, m.writable) for m in dec.mounts] == [(cwd, False)]


def test_zc_nonempty_and_symlink_are_not_docker(tmp_path: Path) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    hits = _zc_hits(_workspace(cfg, env))
    static = _mkdir(hits[0])
    (static / "junk").write_text("x")
    dec = policy.evaluate_policy(cfg, static, [])
    assert dec.kind is DecisionKind.DENY
    assert dec.reason is FallbackReason.CWD_INELIGIBLE
    target = _mkdir(hits[-1])
    link = next(p for p in hits if not p.exists())
    _mkdir(link.parent)
    link.symlink_to(target, target_is_directory=True)
    assert policy.evaluate_policy(cfg, link, []).kind is not DecisionKind.DOCKER


def test_workspace_uses_sandbox_rw_only(tmp_path: Path) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    dec = policy.evaluate_policy(cfg, _workspace(cfg, env), [])
    sandbox = cfg.sandbox_dir.resolve()
    assert dec.kind is DecisionKind.DOCKER
    assert dec.effective_cwd == sandbox
    assert [(m.source, m.writable) for m in dec.mounts] == [(sandbox, True)]
    host = policy.evaluate_policy(cfg, _mkdir(tmp_path.resolve() / "plain"), [])
    assert host.kind is DecisionKind.HOST
    assert host.reason is FallbackReason.CWD_INELIGIBLE


def test_git_roots_rw_and_denied(tmp_path: Path) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    home = Path(env["AGY_REAL_HOME"])
    repo = _mkdir(home / "projects/repo")
    _git_init(repo)
    for cwd in (repo, _mkdir(repo / "src")):
        dec = policy.evaluate_policy(cfg, cwd, [])
        assert dec.kind is DecisionKind.DOCKER
        assert [(m.source, m.writable) for m in dec.mounts] == [(repo, True)]
    for rel in (".", ".dsh/repo", ".config/repo"):
        denied = _mkdir(home / rel)
        _git_init(denied)
        assert policy.evaluate_policy(cfg, denied, []).kind is DecisionKind.DENY


@pytest.mark.parametrize("form", ["space", "equals", "dashdash"])
def test_add_dir_is_readonly(tmp_path: Path, form: str) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    ws = _workspace(cfg, env)
    extra = _mkdir(ws / "img-123")
    forms = {"space": ["--add-dir", str(extra)], "equals": [f"--add-dir={extra}"]}
    forms["dashdash"] = ["--", "--add-dir", str(extra)]
    dec = policy.evaluate_policy(cfg, ws, forms[form])
    assert dec.kind is DecisionKind.DOCKER
    assert all(not m.writable for m in dec.mounts if m.source == extra)


@pytest.mark.parametrize("kind", ["comma", "newline", "denyroot", "parent"])
def test_unsafe_add_dir_denied(tmp_path: Path, kind: str) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    ws = _workspace(cfg, env)
    bad = {"comma": ws / "a,b", "newline": ws / "a\nb"}
    bad.update(denyroot=Path(env["AGY_REAL_HOME"]) / "Desktop", parent=ws)
    dec = policy.evaluate_policy(cfg, ws, ["--add-dir", str(bad[kind])])
    assert dec.kind is DecisionKind.DENY
    assert dec.reason is FallbackReason.UNSAFE_ADD_DIR


@pytest.mark.parametrize("text", [None, "", "off"])
def test_slot_absent_falls_back_to_host(tmp_path: Path, text: str | None) -> None:
    env = _setup_env(tmp_path)
    _write_cli_slot(env, text)
    cfg = load_docker_config(env)
    dec = policy.evaluate_policy(cfg, _workspace(cfg, env), [])
    assert dec.kind is DecisionKind.HOST
    assert dec.reason is FallbackReason.NO_SLOT


def test_invalid_slot_name_denied(tmp_path: Path) -> None:
    env = _setup_env(tmp_path)
    _write_cli_slot(env, "../evil")
    cfg = load_docker_config(env)
    dec = policy.evaluate_policy(cfg, _workspace(cfg, env), [])
    assert dec.kind is DecisionKind.DENY
    assert dec.reason is FallbackReason.INVALID_SLOT


@pytest.mark.parametrize("kind", ["mode", "symlink", "hardlink"])
def test_unsafe_slot_denied(tmp_path: Path, kind: str) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    slot = selection.read_slot_snapshot(cfg).slot_dir
    if kind == "mode":
        slot.chmod(0o755)
    elif kind == "symlink":
        slot.rename(tmp_path.resolve() / "real-slot")
        slot.symlink_to(tmp_path.resolve() / "real-slot", target_is_directory=True)
    else:
        token = slot / TOKEN
        token.unlink()
        os.link(Path(env["AGY_REAL_HOME"]) / ".gemini" / TOKEN_NAME, token)
    dec = policy.evaluate_policy(cfg, _workspace(cfg, env), [])
    assert dec.kind is DecisionKind.DENY
    assert dec.reason is FallbackReason.SLOT_UNSAFE


def test_fallback_audit_and_fail_closed(tmp_path: Path, monkeypatch) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    log = cfg.dispatch_log
    reason = FallbackReason.NO_SLOT
    audit.append_fallback_log(log, reason=reason, slot=SLOT, cwd="/w", req_id="r1")
    text = log.read_text()
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert len(text.splitlines()) == 1 and isinstance(json.loads(text), dict)
    assert reason.value in text and "r1" in text and SLOT in text
    assert "HOST-SECRET" not in text and "SLOT-SECRET" not in text
    log.unlink()
    (tmp_path.resolve() / "other.jsonl").write_text("")
    log.symlink_to(tmp_path.resolve() / "other.jsonl")
    with pytest.raises(AuditWriteError):
        audit.append_fallback_log(log, reason=reason, slot=SLOT, cwd="/w", req_id="r2")
    env["AGY_DOCKER_MODE"] = "off"
    cfg = load_docker_config(env)
    ws = _workspace(cfg, env)
    assert policy.evaluate_policy(cfg, ws, []).reason is FallbackReason.MODE_OFF

    def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError("host CLI must not exec")

    monkeypatch.setattr(dispatch.os, "execv", _boom)
    monkeypatch.setattr(dispatch.os, "execve", _boom)
    assert dispatch.run_dispatch([], cwd=ws, env=env) == 126


def test_dispatch_docker_scrubs_child_env(tmp_path: Path, monkeypatch) -> None:
    env = _setup_env(tmp_path)
    env["AGY_INPUT_PATHS_JSON"] = '["/host/secret"]'
    cfg = load_docker_config(env)
    repo = _mkdir(Path(env["AGY_REAL_HOME"]) / "projects/repo")
    _git_init(repo)
    seen: list[tuple[str, dict[str, str]]] = []

    def _execve(path: str, _argv: list[str], child: dict[str, str]) -> None:
        seen.append((path, child))

    def _no_execv(*_a: object, **_k: object) -> None:
        raise AssertionError("unexpected host execv")

    monkeypatch.setattr(dispatch.os, "execv", _no_execv)
    monkeypatch.setattr(dispatch.os, "execve", _execve)
    monkeypatch.setattr(dispatch.os, "chdir", lambda _p: None)
    _ = dispatch.run_dispatch(["--help"], cwd=repo, env=env)
    path, child = seen[0]
    assert path == str(cfg.launcher_bin)
    assert "AGY_INPUT_PATHS_JSON" not in child
    expected = policy.evaluate_policy(cfg, repo, ["--help"]).identity.digest
    assert child["AGY_DOCKER_EXPECTED_ID"] == expected


def test_git_core_worktree_and_gitdir_file_denied(tmp_path: Path) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    repo = _git_init(_mkdir(tmp_path.resolve() / "parent/repo"))
    subprocess.run(["git", "-C", str(repo), "config", "core.worktree", ".."], check=True)
    assert policy.evaluate_policy(cfg, repo, []).kind is DecisionKind.DENY
    fake = _mkdir(repo.parent / "fake_wt")
    (fake / ".git").write_text("gitdir: ../repo/.git\n")
    assert policy.evaluate_policy(cfg, fake, []).kind is not DecisionKind.DOCKER


def test_sandbox_symlink_to_runtime_denied(tmp_path: Path) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    ws = _workspace(cfg, env)
    target = _mkdir(ws / "runtime" / "agy-home-x")
    shutil.rmtree(cfg.sandbox_dir, ignore_errors=True)
    cfg.sandbox_dir.symlink_to(target, target_is_directory=True)
    dec = policy.evaluate_policy(cfg, ws, [])
    assert dec.kind is DecisionKind.DENY and dec.detail == "sandbox_unsafe"


def test_workspace_unknown_subdir_denied(tmp_path: Path) -> None:
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    sub = _mkdir(_workspace(cfg, env) / "runtime" / "agy-home-1")
    assert policy.evaluate_policy(cfg, sub, []).kind is DecisionKind.DENY


@pytest.mark.parametrize("mode", ["OFF", "Off", "0", "false", "bogus"])
def test_mode_off_case_insensitive_and_unknown_fail_closed(
    tmp_path: Path, mode: str
) -> None:
    env = _setup_env(tmp_path)
    env["AGY_DOCKER_MODE"] = mode
    cfg = load_docker_config(env)
    assert cfg.mode == "off"
    dec = policy.evaluate_policy(cfg, _workspace(cfg, env), [])
    assert dec.kind is DecisionKind.HOST
    assert dec.reason is FallbackReason.MODE_OFF


def test_dispatch_rejects_stale_expected_id_on_host_and_docker_flip(
    tmp_path: Path, monkeypatch
) -> None:
    env = _setup_env(tmp_path)
    ws = _workspace(load_docker_config(env), env)

    def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError("stale expected id must not exec")

    monkeypatch.setattr(dispatch.os, "execv", _boom)
    monkeypatch.setattr(dispatch.os, "execve", _boom)
    env["AGY_DOCKER_EXPECTED_ID"] = "stale-host-id"
    assert dispatch.run_dispatch([], cwd=ws, env=env) == 75
    env["AGY_DOCKER_MODE"] = "off"
    env["AGY_DOCKER_EXPECTED_ID"] = "stale-docker-id"
    assert dispatch.run_dispatch([], cwd=ws, env=env) == 75


@pytest.mark.parametrize(
    "text", ['["/tmp/a",]', '{"a": 1}', '["/tmp/a", 123]', '["/tmp/a", ""]']
)
def test_extra_deny_roots_malformed_fails_closed(tmp_path: Path, text: str) -> None:
    """F-010: malformed extra deny roots must invalidate config and deny."""
    env = _setup_env(tmp_path)
    env["AGY_DOCKER_EXTRA_DENY_ROOTS_JSON"] = text
    cfg = load_docker_config(env)
    assert cfg.extra_deny_roots_valid is False
    ws = _workspace(cfg, env)
    assert policy.evaluate_policy(cfg, ws, []).kind is DecisionKind.DENY


def test_default_dsh_workspace_img_add_dir_allowed_and_other_dsh_denied(
    tmp_path: Path,
) -> None:
    """F-013: default .dsh workspace allows img-* add-dirs, denies other .dsh."""
    root = tmp_path.resolve()
    home = _mkdir(root / "home")
    env = {
        "HOME": str(home),
        "AGY_REAL_HOME": str(home),
        "AGY_DOCKER_IMAGE": "test-img:1",
    }
    cfg = load_docker_config(env)
    bridge = home / ".dsh/bridges/agy-bridge"
    launch = home / ".config/agy-launch"
    ws = _mkdir(bridge / "workspace")
    _mkdir(home / ".gemini")
    host_token = home / ".gemini" / TOKEN_NAME
    host_token.write_text("HOST-SECRET\n")
    host_token.chmod(0o600)
    for base in (bridge, launch):
        _mkdir(base)
        (base / "cli-slot").write_text(SLOT + "\n")
        (base / "image-id").write_text("test-img:1\n")
    for slot in _slot_dirs(cfg, root, home, bridge, launch):
        _make_slot(slot)
    snap = selection.read_slot_snapshot(cfg)
    if snap.slot_dir is not None:
        _make_slot(snap.slot_dir)
    img = _mkdir(ws / "img-test1")
    other = _mkdir(home / ".dsh/other")
    _mkdir(ws / "runtime")
    allowed = policy.evaluate_policy(cfg, ws, ["--add-dir", str(img)])
    assert allowed.kind is DecisionKind.DOCKER
    outside = policy.evaluate_policy(cfg, ws, ["--add-dir", str(other)])
    assert outside.kind is DecisionKind.DENY
    runtime = policy.evaluate_policy(cfg, ws, ["--add-dir", str(ws / "runtime")])
    assert runtime.kind is DecisionKind.DENY


def test_quote_in_add_dir_denied(tmp_path: Path) -> None:
    """P2-RW-001: double quotes in add-dir paths must never reach docker argv."""
    env = _setup_env(tmp_path)
    cfg = load_docker_config(env)
    ws = _workspace(cfg, env)
    quoted = ws / 'img-a"b'
    dec = policy.evaluate_policy(cfg, ws, ["--add-dir", str(quoted)])
    assert dec.kind is DecisionKind.DENY
