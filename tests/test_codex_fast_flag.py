"""Unit tests for L0/L1 restart-free Codex `fast` live flag policy and store."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.stdio_resident import codex_fast_flag_store as store  # noqa: E402
from core.stdio_resident import codex_protocol_fsm as fsm  # noqa: E402
from core.stdio_resident import codex_service_tier as st  # noqa: E402


def _write_flag(path: Path, payload: dict[str, object]) -> None:
    _ = path.write_text(json.dumps(payload), encoding="utf-8")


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


def test_nb_r2_01_nondict_json_and_tmp_cleanup_on_replace_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}
    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    assert store.read_live_fast_flag(env) == st.LiveFastFlagState(fast_all=True, killswitch=False)

    for raw_payload in ("[]", '"s"'):
        _ = flag_path.write_text(raw_payload, encoding="utf-8")
        assert store.read_live_fast_flag(env) == st.LiveFastFlagState()

    def _boom(_src: object, _dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="disk full"):
        _ = store.write_live_fast_flag(flag_path, st.LiveFastFlagState(fast_all=True))
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_fast_blk_05_protocol_event_flag_state_and_no_dict_leak() -> None:
    flag_state = st.LiveFastFlagState(fast_all=True, killswitch=False)
    enriched = st.enrich_service_tier_params({"model": "gpt-6.1-sol"}, flag_state=flag_state)
    assert "service_tier_flag_state" not in enriched
    assert enriched["service_tier"] == "fast"
    ev = fsm.ProtocolEvent(fsm.EventKind.START_TURN, enriched, flag_state=flag_state)
    assert ev.flag_state == flag_state
