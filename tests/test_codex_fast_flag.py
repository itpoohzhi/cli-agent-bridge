"""Deterministic tests for restart-free Codex `fast` live flag and CLI."""

from __future__ import annotations

import ast
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.stdio_resident import codex_fast_flag_store as store  # noqa: E402
from core.stdio_resident import codex_protocol_fsm as fsm  # noqa: E402
from core.stdio_resident import codex_service_tier as st  # noqa: E402
from core.stdio_resident.codex_driver import CodexAppServerV2Driver  # noqa: E402
from scripts import codex_fast  # noqa: E402


def _write_flag(path: Path, payload: dict[str, object]) -> None:
    _ = path.write_text(json.dumps(payload), encoding="utf-8")


class _FakeLine:
    def __init__(self, line: str) -> None:
        self.line: str = line
        self.is_stderr: bool = False


class _FakeHandle:
    def __init__(self, responses: list[str]) -> None:
        self._responses: list[str] = list(responses)
        self.written: list[dict[str, object]] = []

    def write(self, data: bytes) -> None:
        self.written.append(cast("dict[str, object]", json.loads(data.decode("utf-8"))))

    def read_stdout_line(self, timeout_s: float = 0.0) -> _FakeLine | None:
        _ = timeout_s
        return _FakeLine(self._responses.pop(0)) if self._responses else None


def test_default_fast_all_disabled(tmp_path: Path) -> None:
    env = {st.FAST_FLAG_PATH_ENV: str(tmp_path / "codex-fast-flag.json")}
    flag_state = store.read_live_fast_flag(env)
    assert flag_state == st.LiveFastFlagState()
    assert st.is_fast_all_enabled(env, flag_state=flag_state) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env, flag_state=flag_state) == "fast"
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env, flag_state=flag_state) is None


def test_live_flag_enable_and_cache_refresh_without_restart(tmp_path: Path) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}

    s0 = store.read_live_fast_flag(env)
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env, flag_state=s0) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env, flag_state=s0) == "fast"

    _write_flag(flag_path, {"fast_all": True})
    s1 = store.read_live_fast_flag(env)
    assert s1 == st.LiveFastFlagState(fast_all=True, killswitch=False)
    assert st.is_fast_all_enabled(env, flag_state=s1) is True
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env, flag_state=s1) == "fast"
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env, flag_state=s1) == "fast"


def test_live_flag_disable_restores_per_model_default(tmp_path: Path) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}

    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    s1 = store.read_live_fast_flag(env)
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env, flag_state=s1) == "fast"

    _write_flag(flag_path, {"fast_all": False, "killswitch": False})
    s2 = store.read_live_fast_flag(env)
    assert st.is_fast_all_enabled(env, flag_state=s2) is False
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env, flag_state=s2) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env, flag_state=s2) == "fast"


def test_live_killswitch_and_killswitch_file_reset_warm_fsm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    monkeypatch.setenv(st.FAST_FLAG_PATH_ENV, str(flag_path))
    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(st.FAST_KILLSWITCH_PATH_ENV, raising=False)

    _write_flag(flag_path, {"fast_all": True, "killswitch": True})
    s1 = store.read_live_fast_flag()
    assert st.is_service_tier_enabled(flag_state=s1) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", flag_state=s1) is None
    assert st.resolve_codex_service_tier("gpt-6.1-sol", flag_state=s1) is None
    assert st.resolve_turn_wire_tier_with_flag(
        None, "fast", st.TurnWireTierRequest(model="gpt-6.1-terra", current_model="gpt-6.1-terra", flag_state=s1)
    ) == ("default", None)

    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    s2 = store.read_live_fast_flag()
    assert st.resolve_codex_service_tier("gpt-6.1-sol", flag_state=s2) == "fast"

    ks_file = tmp_path / "kill.switch"
    _ = ks_file.write_text("1", encoding="utf-8")
    monkeypatch.setenv(st.FAST_KILLSWITCH_PATH_ENV, str(ks_file))
    s3 = store.read_live_fast_flag()
    assert st.is_service_tier_enabled(flag_state=s3) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", flag_state=s3) is None
    assert st.resolve_codex_service_tier("gpt-6.1-sol", flag_state=s3) is None
    assert st.resolve_turn_wire_tier_with_flag(
        None, "fast", st.TurnWireTierRequest(model="gpt-6.1-sol", current_model="gpt-6.1-sol", flag_state=s3)
    ) == ("default", None)


def test_env_service_tier_disabled_beats_fast_all_and_flag_file(tmp_path: Path) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    env = {
        st.SERVICE_TIER_ENABLED_ENV: "0",
        st.FAST_ALL_ENV: "1",
        st.FAST_FLAG_PATH_ENV: str(flag_path),
    }
    flag_state = store.read_live_fast_flag(env)
    assert st.is_service_tier_enabled(env, flag_state=flag_state) is False
    assert st.is_fast_all_enabled(env, flag_state=flag_state) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env, flag_state=flag_state) is None
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env, flag_state=flag_state) is None


def test_corrupt_flag_json_fails_safe_to_default_policy(tmp_path: Path) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    _ = flag_path.write_text("{not-valid-json", encoding="utf-8")
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}

    flag_state = store.read_live_fast_flag(env)
    assert flag_state == st.LiveFastFlagState()
    assert st.is_service_tier_enabled(env, flag_state=flag_state) is True
    assert st.is_fast_all_enabled(env, flag_state=flag_state) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env, flag_state=flag_state) == "fast"
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env, flag_state=flag_state) is None


def test_effective_env_preserves_live_flag_keys_l2_fast_01(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag_path = str(tmp_path / "codex-fast-flag.json")
    state_dir = str(tmp_path / "state")
    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    monkeypatch.setenv(st.FAST_FLAG_PATH_ENV, flag_path)
    monkeypatch.setenv(st.FAST_ALL_ENV, "1")
    monkeypatch.setenv("BRIDGE_STATE_DIR", state_dir)

    assert st.effective_env_for_service_tier(None) is None
    assert st.effective_env_for_service_tier({"UNRELATED_KEY": "x"}) is None

    eff = st.effective_env_for_service_tier({st.MODEL_SERVICE_TIERS_ENV: ""})
    assert eff is not None
    assert eff[st.MODEL_SERVICE_TIERS_ENV] == ""
    assert eff[st.FAST_FLAG_PATH_ENV] == flag_path
    assert eff[st.FAST_ALL_ENV] == "1"
    assert eff["BRIDGE_STATE_DIR"] == state_dir


def test_warm_driver_and_fsm_live_toggle_on_off_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(st.FAST_ALL_ENV, raising=False)
    monkeypatch.delenv(st.FAST_KILLSWITCH_PATH_ENV, raising=False)

    flag_path = tmp_path / "codex-fast-flag.json"
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}
    handle = _FakeHandle(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"userAgent": "codex-test"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-warm"}}}),
        ]
    )
    driver = CodexAppServerV2Driver()
    assert driver.run_handshake(handle, timeout_s=1.0) is True
    assert driver.prepare_turn(handle, {"model": "gpt-6.1-sol", "env": env}, timeout_s=1.0) is True

    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    frame_on = cast("dict[str, object]", json.loads(driver.encode_turn("t1", {"model": "gpt-6.1-sol", "env": env}).decode("utf-8")))
    assert cast("dict[str, object]", frame_on["params"])["serviceTier"] == "fast"
    assert driver.perform_turn_teardown(handle, {}) is True

    _write_flag(flag_path, {"fast_all": False, "killswitch": False})
    frame_off = cast("dict[str, object]", json.loads(driver.encode_turn("t2", {"model": "gpt-6.1-sol", "env": env}).decode("utf-8")))
    assert cast("dict[str, object]", frame_off["params"])["serviceTier"] == "default"
    assert driver.perform_turn_teardown(handle, {}) is True

    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    frame_on2 = cast("dict[str, object]", json.loads(driver.encode_turn("t3", {"model": "gpt-6.1-sol", "env": env}).decode("utf-8")))
    assert cast("dict[str, object]", frame_on2["params"])["serviceTier"] == "fast"
    assert driver.perform_turn_teardown(handle, {}) is True

    _write_flag(flag_path, {"fast_all": False, "killswitch": True})
    frame_kill = cast("dict[str, object]", json.loads(driver.encode_turn("t4", {"model": "gpt-6.1-sol", "env": env}).decode("utf-8")))
    assert cast("dict[str, object]", frame_kill["params"])["serviceTier"] == "default"


def test_l0_policy_and_fsm_have_zero_io_imports() -> None:
    forbidden = {"codex_fast_flag_store", "pathlib", "json"}
    for rel in ("core/stdio_resident/codex_service_tier.py", "core/stdio_resident/codex_protocol_fsm.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.update(node.module.split("."))
                imported.update(alias.name.split(".")[0] for alias in node.names)
        assert not (imported & forbidden), f"{rel} imported forbidden modules: {imported & forbidden}"


def test_cli_codex_fast_lifecycle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    flag_path = tmp_path / "state" / "codex-fast-flag.json"
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}

    def _run(*cli_args: str) -> st.CodexFastStatus:
        assert codex_fast.main([*cli_args, "--flag-path", str(flag_path)]) == 0
        raw_obj = cast("object", json.loads(capsys.readouterr().out))
        assert isinstance(raw_obj, dict)
        raw = cast("dict[str, object]", raw_obj)
        return st.CodexFastStatus(
            fast_all=bool(raw["fast_all"]),
            killswitch=bool(raw["killswitch"]),
            service_tier_enabled=bool(raw["service_tier_enabled"]),
            flag_path=str(raw["flag_path"]),
        )

    s0 = _run("status")
    assert flag_path.exists() is False
    assert s0 == st.CodexFastStatus(
        fast_all=False,
        killswitch=False,
        service_tier_enabled=True,
        flag_path=str(flag_path),
    )

    s1 = _run("on")
    assert flag_path.exists() is True
    assert s1.fast_all is True
    assert s1.killswitch is False
    assert s1.service_tier_enabled is True
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env, flag_state=store.read_live_fast_flag(env)) == "fast"

    s2 = _run("off")
    assert s2.fast_all is False
    assert s2.killswitch is False
    assert s2.service_tier_enabled is True
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env, flag_state=store.read_live_fast_flag(env)) is None

    s3 = _run("kill")
    assert s3.fast_all is False
    assert s3.killswitch is True
    assert s3.service_tier_enabled is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env, flag_state=store.read_live_fast_flag(env)) is None

    s4 = _run("unkill")
    assert s4.fast_all is False
    assert s4.killswitch is False
    assert s4.service_tier_enabled is True
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env, flag_state=store.read_live_fast_flag(env)) == "fast"


def test_fast_blk_01_ctx_env_without_path_keys_reads_default_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (
        "BRIDGE_STATE_DIR",
        st.FAST_FLAG_PATH_ENV,
        st.FAST_KILLSWITCH_PATH_ENV,
        st.SERVICE_TIER_ENABLED_ENV,
        st.FAST_ALL_ENV,
    ):
        monkeypatch.delenv(key, raising=False)

    def _state_dir(env: Mapping[str, str] | None = None) -> Path:
        _ = env
        return tmp_path

    monkeypatch.setattr(store, "resolve_state_dir", _state_dir)

    default_flag = tmp_path / "codex-fast-flag.json"
    _write_flag(default_flag, {"fast_all": True, "killswitch": False})
    ctx_env = {st.SERVICE_TIER_ENABLED_ENV: "1"}
    handle = _FakeHandle(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"userAgent": "codex-test"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-blk01"}}}),
        ]
    )
    driver = CodexAppServerV2Driver()
    assert driver.run_handshake(handle, timeout_s=1.0) is True
    assert driver.prepare_turn(handle, {"model": "gpt-6.1-sol", "env": ctx_env}, timeout_s=1.0) is True
    assert cast("dict[str, object]", handle.written[2]["params"])["serviceTier"] == "fast"

    _write_flag(default_flag, {"fast_all": True, "killswitch": True})
    frame_kill = cast(
        "dict[str, object]",
        json.loads(driver.encode_turn("t-kill", {"model": "gpt-6.1-sol", "env": ctx_env}).decode("utf-8")),
    )
    assert cast("dict[str, object]", frame_kill["params"])["serviceTier"] == "default"


def test_fast_blk_02_fd_security_and_killswitch_lstat(tmp_path: Path) -> None:
    real_flag = tmp_path / "real.json"
    _write_flag(real_flag, {"fast_all": True, "killswitch": False})
    link_flag = tmp_path / "link.json"
    link_flag.symlink_to(real_flag)
    assert store.read_live_fast_flag({st.FAST_FLAG_PATH_ENV: str(link_flag)}) == st.LiveFastFlagState()

    fifo_flag = tmp_path / "fifo.json"
    os.mkfifo(fifo_flag)
    assert store.read_live_fast_flag({st.FAST_FLAG_PATH_ENV: str(fifo_flag)}) == st.LiveFastFlagState()

    big_flag = tmp_path / "big.json"
    _ = big_flag.write_text(json.dumps({"fast_all": True, "pad": "x" * 5000}), encoding="utf-8")
    assert store.read_live_fast_flag({st.FAST_FLAG_PATH_ENV: str(big_flag)}) == st.LiveFastFlagState()

    deep_flag = tmp_path / "deep.json"
    _ = deep_flag.write_text("[" * 1500 + "1" + "]" * 1500, encoding="utf-8")
    assert store.read_live_fast_flag({st.FAST_FLAG_PATH_ENV: str(deep_flag)}) == st.LiveFastFlagState()

    assert store.read_live_fast_flag({st.FAST_FLAG_PATH_ENV: str(tmp_path / "bad\x00.json")}) == st.LiveFastFlagState()
    assert store.is_fast_killswitch_file_active({st.FAST_KILLSWITCH_PATH_ENV: str(tmp_path / "bad\x00.ks")}) is False

    real_ks = tmp_path / "real.ks"
    _ = real_ks.write_text("1", encoding="utf-8")
    link_ks = tmp_path / "link.ks"
    link_ks.symlink_to(real_ks)
    assert store.is_fast_killswitch_file_active({st.FAST_KILLSWITCH_PATH_ENV: str(real_ks)}) is True
    assert store.is_fast_killswitch_file_active({st.FAST_KILLSWITCH_PATH_ENV: str(link_ks)}) is False


def test_fast_blk_03_cli_does_not_import_codex_service_tier() -> None:
    tree = ast.parse((ROOT / "scripts/codex_fast.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[-1] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.update(node.module.split("."))
            imported.update(alias.name.split(".")[0] for alias in node.names)
    assert "codex_service_tier" not in imported


def test_fast_blk_04_unkill_preserves_fast_all_with_external_killswitch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    ks_file = tmp_path / "external.killswitch"
    _ = ks_file.write_text("1", encoding="utf-8")
    _write_flag(flag_path, {"fast_all": True, "killswitch": True})
    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(st.FAST_ALL_ENV, raising=False)
    monkeypatch.setenv(st.FAST_KILLSWITCH_PATH_ENV, str(ks_file))

    assert codex_fast.main(["status", "--flag-path", str(flag_path)]) == 0
    st_out = cast("dict[str, object]", json.loads(capsys.readouterr().out))
    assert st_out["service_tier_enabled"] is False

    assert codex_fast.main(["unkill", "--flag-path", str(flag_path)]) == 0
    unkill_out = cast("dict[str, object]", json.loads(capsys.readouterr().out))
    assert unkill_out["service_tier_enabled"] is False
    assert store.read_raw_live_fast_flag({st.FAST_FLAG_PATH_ENV: str(flag_path)}) == st.LiveFastFlagState(
        fast_all=True, killswitch=False
    )

    ks_file.unlink()
    assert codex_fast.main(["status", "--flag-path", str(flag_path)]) == 0
    after_out = cast("dict[str, object]", json.loads(capsys.readouterr().out))
    assert after_out["fast_all"] is True
    assert after_out["killswitch"] is False
    assert after_out["service_tier_enabled"] is True


def test_fast_blk_05_protocol_event_flag_state_and_no_dict_leak() -> None:
    flag_state = st.LiveFastFlagState(fast_all=True, killswitch=False)
    enriched = st.enrich_service_tier_params({"model": "gpt-6.1-sol"}, flag_state=flag_state)
    assert "service_tier_flag_state" not in enriched
    assert enriched["service_tier"] == "fast"
    ev = fsm.ProtocolEvent(fsm.EventKind.START_TURN, enriched, flag_state=flag_state)
    assert ev.flag_state == flag_state
