# pyright: strict
"""REQ-002: lazy secure dotenv fallback, control-char validation, traceback hygiene and rotation."""
from __future__ import annotations
from collections.abc import Iterable, Iterator, Mapping, Sequence
from email.message import Message
import inspect
import json
import os
from pathlib import Path
import plistlib
from types import MappingProxyType, TracebackType
from typing import cast
from urllib.request import Request
import pytest
from adapters.bridge_env_io import BridgeEnvIOError
from core.bridge_env_schema import MAX_COMMON_ENV_BYTES
from deploy import rollout_model
from deploy.rollout_driver import Rollout
from deploy.rollout_model import AGY_PROFILE, HUB_PROFILE, RolloutError, ServiceProfile, auth_token
from deploy.rollout_transaction import Config, Opener, active_generation

_SECRET_SENTINEL = "S3CR3T-SENTINEL-DO-NOT-LEAK-94721"
_SHA_OLD, _SHA_NEW = "a" * 40, "b" * 40
_VM_OK = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:  200000.\nPages inactive:  1.\nPages speculative:  1.\n"

def _write_secure_env(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path
def _setenv(monkeypatch: pytest.MonkeyPatch, mapping: Mapping[str, str]) -> None:
    for key, value in mapping.items():
        monkeypatch.setenv(key, value)
def _contains_sentinel(value: object, sentinel: str, seen: set[int]) -> bool:
    if (obj_id := id(value)) in seen:
        return False
    seen.add(obj_id)
    if isinstance(value, str):
        return sentinel in value
    if isinstance(value, (bytes, bytearray)):
        return sentinel.encode("utf-8") in value
    if isinstance(value, Mapping):
        return any(_contains_sentinel(k, sentinel, seen) or _contains_sentinel(v, sentinel, seen) for k, v in cast(Mapping[object, object], value).items())
    return isinstance(value, (list, tuple, set, frozenset)) and any(_contains_sentinel(i, sentinel, seen) for i in tuple(cast(Iterable[object], value)))
def _assert_clean_branch2(exc: RolloutError, profile: ServiceProfile, reason: str, caplog_text: str, *, allow_param_environ: bool = False) -> None:
    assert str(exc) == f"{' or '.join(profile.token_envs)} is required ({reason})"
    assert all(x is None for x in (exc.__cause__, exc.__context__)) and _SECRET_SENTINEL not in str(exc) and _SECRET_SENTINEL not in caplog_text
    cur: TracebackType | None = exc.__traceback__
    assert cur is not None
    callees: list[TracebackType] = []
    while (cur := cur.tb_next) is not None:  # Skip pytest.raises frame; inspect auth_token and callees.
        callees.append(cur)
    assert any(f.tb_frame.f_code.co_name == "auth_token" for f in callees)
    for f in callees:
        loc = dict(f.tb_frame.f_locals)
        if allow_param_environ and f.tb_frame.f_code.co_name == "auth_token":
            loc.pop("environ", None)
        assert {"raw_bytes", "text", "parsed"}.isdisjoint(loc)
        assert not _contains_sentinel(loc, _SECRET_SENTINEL, set()), f"Sentinel leaked in {f.tb_frame.f_code.co_name}: {sorted(loc)}"
def _assert_branch1(exc: RolloutError, profile: ServiceProfile) -> None:
    assert str(exc) == f"{' or '.join(profile.token_envs)} is required" and all(x is None for x in (exc.__cause__, exc.__context__))
def _expect_b1(profile: ServiceProfile, environ: Mapping[str, str] | None = None) -> None:
    with pytest.raises(RolloutError) as exc_info:
        auth_token(profile) if environ is None else auth_token(profile, environ=environ)
    _assert_branch1(exc_info.value, profile)
def _expect_b2(profile: ServiceProfile, reason: str, caplog: pytest.LogCaptureFixture, environ: Mapping[str, str] | None = None) -> None:
    with pytest.raises(RolloutError) as exc_info:
        auth_token(profile) if environ is None else auth_token(profile, environ=environ)
    _assert_clean_branch2(exc_info.value, profile, reason, caplog.text, allow_param_environ=environ is not None)
def _install_io_spies(monkeypatch: pytest.MonkeyPatch, *, spy_resolve: bool = False) -> dict[str, int]:
    calls, orig_r, orig_res = {"read": 0, "resolve": 0}, rollout_model.read_secure_common_env_bytes, rollout_model.resolve_env_file_path
    def spy_read(path: Path, *, expected_uid: int | None = None, max_bytes: int = MAX_COMMON_ENV_BYTES) -> tuple[bytes, int, int]:
        calls["read"] += 1
        return orig_r(path, expected_uid=expected_uid, max_bytes=max_bytes)
    def spy_res(environ: Mapping[str, str] | None = None) -> Path:
        calls["resolve"] += 1
        return orig_res(environ)
    monkeypatch.setattr(rollout_model, "read_secure_common_env_bytes", spy_read)
    if spy_resolve:
        monkeypatch.setattr(rollout_model, "resolve_env_file_path", spy_res)
    return calls

@pytest.fixture(autouse=True)
def _isolated_auth_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in ("BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY", "AGY_BRIDGE_KEY", "HUB_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", str(tmp_path / "missing.env"))
    yield

def test_hub_priority_and_foreign_key_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = _write_secure_env(tmp_path / "hub.env", "HUB_API_KEY=ignored-hub\nOPENAI_API_KEY=ignored-oai\nAGY_BRIDGE_KEY=ignored-agy\nBRIDGE_KEY=file-primary\nDROID_DSH_BRIDGE_KEY=file-secondary\n")
    monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", str(f))
    for env_kv, text, exp in (
        ({}, None, "file-primary"),
        ({}, "BRIDGE_KEY=   \nDROID_DSH_BRIDGE_KEY=file-secondary\n", "file-secondary"),
        ({"DROID_DSH_BRIDGE_KEY": "env-secondary"}, "BRIDGE_KEY=file-primary\n", "env-secondary"),
        ({"BRIDGE_KEY": "   "}, None, "env-secondary"),
        ({"BRIDGE_KEY": "env-primary"}, None, "env-primary"),
    ):
        _setenv(monkeypatch, env_kv)
        if text is not None:
            _write_secure_env(f, text)
        assert auth_token(HUB_PROFILE) == exp
    for k in ("BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY"):
        monkeypatch.delenv(k)
    _setenv(monkeypatch, {"HUB_API_KEY": "ignored-hub", "OPENAI_API_KEY": "ignored-oai", "AGY_BRIDGE_KEY": "ignored-agy"})
    _write_secure_env(f, "HUB_API_KEY=ignored\nOPENAI_API_KEY=ignored\nAGY_BRIDGE_KEY=ignored\n")
    _expect_b1(HUB_PROFILE)

def test_agy_strict_scope_ignores_hub_and_foreign_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = _write_secure_env(tmp_path / "agy.env", "BRIDGE_KEY=hub-1\nDROID_DSH_BRIDGE_KEY=hub-2\nHUB_API_KEY=hub-3\nOPENAI_API_KEY=oai\n")
    _setenv(monkeypatch, {"BRIDGE_ENV_FILE_PATH": str(f), "BRIDGE_KEY": "env-hub-1", "DROID_DSH_BRIDGE_KEY": "env-hub-2", "HUB_API_KEY": "env-hub-3", "OPENAI_API_KEY": "env-oai"})
    _expect_b1(AGY_PROFILE)
    _write_secure_env(f, "BRIDGE_KEY=hub-1\nAGY_BRIDGE_KEY=agy-from-file\n")
    assert auth_token(AGY_PROFILE) == "agy-from-file"
    monkeypatch.setenv("AGY_BRIDGE_KEY", "agy-from-env")
    assert auth_token(AGY_PROFILE) == "agy-from-env"

def test_preserves_raw_token_without_stripping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "  raw-tok\t "
    assert auth_token(HUB_PROFILE, environ={"BRIDGE_KEY": raw}) == raw
    monkeypatch.setenv("BRIDGE_KEY", raw)
    assert auth_token(HUB_PROFILE) == raw
    monkeypatch.delenv("BRIDGE_KEY")
    monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", str(_write_secure_env(tmp_path / "raw.env", f'BRIDGE_KEY="{raw}"\n')))
    assert auth_token(HUB_PROFILE) == raw

@pytest.mark.parametrize("mapping", [{}, {"BRIDGE_KEY": "   "}, {"BRIDGE_KEY": "", "DROID_DSH_BRIDGE_KEY": "\t"}])
def test_explicit_environ_performs_zero_file_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mapping: dict[str, str]) -> None:
    f = _write_secure_env(tmp_path / "valid.env", "BRIDGE_KEY=file-tok\nAGY_BRIDGE_KEY=file-agy\n")
    _setenv(monkeypatch, {"BRIDGE_ENV_FILE_PATH": str(f), "BRIDGE_KEY": "os-env-tok", "AGY_BRIDGE_KEY": "os-env-agy"})
    calls = _install_io_spies(monkeypatch, spy_resolve=True)
    _expect_b1(HUB_PROFILE, mapping)
    assert calls == {"read": 0, "resolve": 0}
    assert auth_token(HUB_PROFILE, environ={"BRIDGE_KEY": "explicit-tok"}) == "explicit-tok"
    assert calls == {"read": 0, "resolve": 0}

@pytest.mark.parametrize("bad_value", ["\n", "tok\r\n", "tok\x00", f"{_SECRET_SENTINEL}\r"])
def test_control_chars_rejected_before_strip_in_environ_and_os_environ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, bad_value: str) -> None:
    monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", str(_write_secure_env(tmp_path / "valid.env", "BRIDGE_KEY=file-tok\n")))
    calls = _install_io_spies(monkeypatch)
    _expect_b2(HUB_PROFILE, "invalid_token_control_char", caplog, {"BRIDGE_KEY": bad_value, "DROID_DSH_BRIDGE_KEY": "valid-alt"})
    _expect_b2(AGY_PROFILE, "invalid_token_control_char", caplog, {"AGY_BRIDGE_KEY": bad_value})
    assert calls["read"] == 0
    if "\x00" in bad_value:  # POSIX forbids embedded NUL in os.environ; covered via explicit environ and .env.
        return
    _setenv(monkeypatch, {"BRIDGE_KEY": bad_value, "DROID_DSH_BRIDGE_KEY": "valid-alt"})
    _expect_b2(HUB_PROFILE, "invalid_token_control_char", caplog)
    monkeypatch.setenv("AGY_BRIDGE_KEY", bad_value)
    _expect_b2(AGY_PROFILE, "invalid_token_control_char", caplog)
    assert calls["read"] == 0

def test_control_chars_rejected_in_dotenv_without_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    f = _write_secure_env(tmp_path / "nul.env", f"BRIDGE_KEY={_SECRET_SENTINEL}\x00\nDROID_DSH_BRIDGE_KEY=valid-alt\n")
    monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", str(f))
    _expect_b2(HUB_PROFILE, "invalid_token_control_char", caplog)
    _write_secure_env(f, "BRIDGE_KEY=placeholder\n")
    for bad in ("\n", f"{_SECRET_SENTINEL}\r\n"):
        def fake_parse(_text: str, v: str = bad) -> dict[str, str]: return {"BRIDGE_KEY": v, "DROID_DSH_BRIDGE_KEY": "valid-alt"}
        monkeypatch.setattr(rollout_model, "parse_env_text", fake_parse)
        _expect_b2(HUB_PROFILE, "invalid_token_control_char", caplog)

def test_file_not_found_fails_closed_without_home_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home, empty_home = tmp_path / "home", tmp_path / "empty-home"
    empty_home.mkdir()
    _write_secure_env(fake_home / ".dsh" / ".env", "BRIDGE_KEY=home-hub\nAGY_BRIDGE_KEY=home-agy\n")
    for home, path in ((fake_home, str(tmp_path / "explicit-missing.env")), (empty_home, None)):
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", path) if path else monkeypatch.delenv("BRIDGE_ENV_FILE_PATH", raising=False)
        for profile in (HUB_PROFILE, AGY_PROFILE):
            _expect_b1(profile)
    monkeypatch.setenv("HOME", str(fake_home))
    assert (auth_token(HUB_PROFILE), auth_token(AGY_PROFILE)) == ("home-hub", "home-agy")

def test_dotenv_grammar_and_unclosed_quote_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = _write_secure_env(tmp_path / "grammar.env", " # comment\nexport BRIDGE_KEY='first=1#kept' # inline\nexport BRIDGE_KEY=\"second=2#kept\"\nDROID_DSH_BRIDGE_KEY=alt=3 # trailing\n")
    monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", str(f))
    before = dict(os.environ)
    for content, exp in ((None, "second=2#kept"), ('BRIDGE_KEY="good-top"\nBRIDGE_KEY="unclosed\n', "good-top"), ('BRIDGE_KEY="unclosed\nBRIDGE_KEY="good-bottom"\n', "good-bottom"), ('BRIDGE_KEY="unclosed\nDROID_DSH_BRIDGE_KEY="good-alt"\n', "good-alt")):
        if content is not None:
            _write_secure_env(f, content)
        assert auth_token(HUB_PROFILE) == exp
        assert dict(os.environ) == before
    _write_secure_env(f, 'BRIDGE_KEY="unclosed\n')
    _expect_b1(HUB_PROFILE)
    assert dict(os.environ) == before

def test_branch2_fs_path_type_and_mode_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    target = _write_secure_env(tmp_path / "target.env", f"BRIDGE_KEY={_SECRET_SENTINEL}\n")
    link, fifo = tmp_path / "link.env", tmp_path / "pipe.env"
    link.symlink_to(target)
    os.mkfifo(fifo, 0o600)
    os.chmod(insecure := _write_secure_env(tmp_path / "insecure.env", f"BRIDGE_KEY={_SECRET_SENTINEL}\n"), 0o644)
    os.link(hl_src := _write_secure_env(tmp_path / "hl_src.env", f"BRIDGE_KEY={_SECRET_SENTINEL}\n"), tmp_path / "hl_dst.env")
    for path, code in ((link, "SYMLINK_FORBIDDEN"), (fifo, "NOT_REGULAR_FILE"), (insecure, "INSECURE_PERMISSIONS"), (hl_src, "HARDLINK_FORBIDDEN")):
        monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", str(path))
        _expect_b2(HUB_PROFILE, f"bridge_env_io_error:{code}", caplog)

def test_branch2_size_relative_and_utf8_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    big = _write_secure_env(tmp_path / "big.env", f"BRIDGE_KEY={_SECRET_SENTINEL}\n" + "#" * (MAX_COMMON_ENV_BYTES + 1))
    bad_utf8 = _write_secure_env(tmp_path / "bad_utf8.env", b"BRIDGE_KEY=\xff\xfe" + _SECRET_SENTINEL.encode("utf-8"))
    for path, reason in ((str(big), "bridge_env_io_error:ENV_TOO_LARGE"), ("relative/missing.env", "bridge_env_io_error:RELATIVE_PATH"), (str(bad_utf8), "invalid_utf8")):
        monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", path)
        _expect_b2(HUB_PROFILE, reason, caplog)

@pytest.mark.parametrize("code", ["WRONG_OWNER", "IO_ERROR"])
def test_branch2_injected_bridge_env_io_errors(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, code: str) -> None:
    def fail_read(_path: Path, **_kwargs: object) -> tuple[bytes, int, int]: raise BridgeEnvIOError(code, f"detail with {_SECRET_SENTINEL}")
    monkeypatch.setattr(rollout_model, "read_secure_common_env_bytes", fail_read)
    _expect_b2(HUB_PROFILE, f"bridge_env_io_error:{code}", caplog)

class _FakeResponse:
    def __init__(self, status: int, sha: str, body: dict[str, object], boot: str = "1.0") -> None:
        self.status, self.headers = status, Message()
        self.headers["X-Bridge-Git-Head-Sha"], self.headers["X-Bridge-Boot-Ts"] = sha, boot
        self._body = json.dumps(body).encode("utf-8")
    def __enter__(self) -> _FakeResponse: return self
    def __exit__(self, *_args: object) -> bool: return False
    def read(self, size: int) -> bytes: return self._body[:size]

def _write_agy_plist(root: Path, label: str, port: int) -> Path:
    rel, agy = root / label, root / label / "bridges" / "agy-bridge"
    agy.mkdir(parents=True, exist_ok=True)
    (agy / "start.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    work, clean, path = rel / "ws", rel / "clean", root / f"{label}.plist"
    env = {"AGY_BRIDGE_PORT": str(port), "AGY_BRIDGE_WORKSPACE": str(work), "AGY_WORKSPACE": str(work), "AGY_BRIDGE_ROOT": str(agy), "AGY_BRIDGE_CLEAN_HOME": str(clean), "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(root / "agy-dynamic-config.json"), "BRIDGE_EXIT_TIMEOUT_S": "180", "BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB": "1024"}
    path.write_bytes(plistlib.dumps({"Label": label, "ExitTimeOut": 180, "EnvironmentVariables": env, "WorkingDirectory": str(work), "ProgramArguments": ["/bin/bash", str(agy / "start.sh")], "StandardOutPath": str(agy / "logs" / "bridge.out"), "StandardErrorPath": str(agy / "logs" / "bridge.err")}))
    return path

def _make_agy_config(root: Path) -> Config:
    agents, control = root / "LaunchAgents", root / "port.txt"
    agents.mkdir()
    control.write_bytes(b"19887\n")
    proxy = agents / "proxy.plist"
    proxy.write_bytes(plistlib.dumps({"Label": "proxy", "KeepAlive": True, "ProgramArguments": ["python3", "accept_proxy.py", "--listen-port", "9887", "--backend-port", "19887", "--control-file", str(control)]}))
    blue, green = _write_agy_plist(root, "agy-blue", 19887), _write_agy_plist(root, "agy-green", 19888)
    (agents / "agy-blue.plist").write_bytes(blue.read_bytes())
    return Config(control, proxy, blue, green, agents, "gui/1", 9887, ready_timeout_s=0.05, poll_interval_s=0.001, response_bytes=4096, profile=AGY_PROFILE, pre_drain_timeout_s=0.5)

class _FakeAgyHost:
    def __init__(self, cfg: Config, env_file: Path) -> None:
        self.cfg, self.env_file, self.routed_port = cfg, env_file, 19887
        self.auth_events: list[tuple[str, str, str | None]] = []
    def run(self, argv: Sequence[str], _timeout: float) -> str:
        if argv[0] == "vm_stat":
            return _VM_OK
        return ((argv[2] if "--show-toplevel" in argv else _SHA_NEW) + "\n") if argv[0] == "git" else ("\tpid = 42\n\texit timeout = 180\n" if argv[1] == "print" else "")
    def open(self, request: Request, _timeout: float) -> _FakeResponse:
        port, path, method = int(request.host.split(":")[1]), request.selector, request.get_method()
        if path in ("/v1/models", "/v1/drain"):
            self.auth_events.append((method, path, request.get_header("Authorization")))
        if path == "/v1/models":
            _write_secure_env(self.env_file, "AGY_BRIDGE_KEY=agy-v2\n")  # Rotate .env between Phase A and Phase C.
            return _FakeResponse(200, _SHA_NEW, {"data": []}, boot="2.0")
        if path == "/v1/drain":
            done = method == "GET"
            return _FakeResponse(200, _SHA_OLD, {"ok": True, "draining": True, "state": "stopped" if done else "draining", "active": 0, "active_http_turns": 0, "active_procs": 0, "drain_completed": done}, boot="1.0")
        target = self.routed_port if port == self.cfg.public_port else port
        return _FakeResponse(200, _SHA_OLD if target == 19887 else _SHA_NEW, {"ok": True}, boot="1.0" if target == 19887 else "2.0")
    def kill(self, _pid: int, _sig: int) -> None:
        self.routed_port = int(self.cfg.control_file.read_text())

def test_hub_rotation_without_cache_and_env_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", str(f := _write_secure_env(tmp_path / "hub-rot.env", "BRIDGE_KEY=hub-v1\n")))
    for val in ("hub-v1", "hub-v2"):
        _write_secure_env(f, f"BRIDGE_KEY={val}\n")
        assert auth_token(HUB_PROFILE, environ=None) == val
    seen_auth: list[str | None] = []
    def fake_open(req: Request, _t: float) -> _FakeResponse:
        if req.selector == "/v1/models":
            seen_auth.append(req.get_header("Authorization"))
        return _FakeResponse(200, _SHA_NEW, {"data": []} if req.selector == "/v1/models" else {"ok": True}, boot="2.0")
    roll = Rollout(_make_agy_config(tmp_path), lambda _a, _t: "", cast(Opener, fake_open))
    for val in ("hub-readiness-1", "hub-readiness-2"):
        _write_secure_env(f, f"BRIDGE_KEY={val}\n")
        roll.readiness(19883, _SHA_NEW, lambda: auth_token(HUB_PROFILE))
    assert seen_auth == ["Bearer hub-readiness-1", "Bearer hub-readiness-2"]
    monkeypatch.setenv("BRIDGE_KEY", "hub-os-env")
    roll.readiness(19883, _SHA_NEW, lambda: auth_token(HUB_PROFILE))
    assert seen_auth[-1] == "Bearer hub-os-env"

@pytest.mark.parametrize("env_override", [None, "agy-os-env"])
def test_agy_switch_reads_rotated_dotenv_between_phase_a_and_phase_c(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_override: str | None) -> None:
    f = _write_secure_env(tmp_path / "agy-rot.env", "AGY_BRIDGE_KEY=agy-v1\n")
    monkeypatch.setenv("BRIDGE_ENV_FILE_PATH", str(f))
    if env_override is not None:
        monkeypatch.setenv("AGY_BRIDGE_KEY", env_override)
    host = _FakeAgyHost(cfg := _make_agy_config(tmp_path), f)
    monkeypatch.setattr(os, "kill", host.kill)
    active, candidate = active_generation(cfg)
    Rollout(cfg, host.run, cast(Opener, host.open)).switch(active, candidate)
    exp_a, exp_c = f"Bearer {env_override or 'agy-v1'}", f"Bearer {env_override or 'agy-v2'}"
    assert host.auth_events == [("GET", "/v1/models", exp_a), ("POST", "/v1/drain", exp_c), ("GET", "/v1/drain", exp_c)]

def test_contains_sentinel_scans_frame_locals_proxy() -> None:
    assert (frame := inspect.currentframe()) is not None and not _contains_sentinel(frame.f_locals, _SECRET_SENTINEL, set())
    nested: Mapping[str, object] = MappingProxyType({"k": _SECRET_SENTINEL})
    assert _contains_sentinel(frame.f_locals, _SECRET_SENTINEL, set()) and _contains_sentinel(nested, _SECRET_SENTINEL, set())
