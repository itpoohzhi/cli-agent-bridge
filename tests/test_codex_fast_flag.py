"""Deterministic tests for restart-free Codex `fast` live flag and CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.stdio_resident import codex_fast_flag_store as store  # noqa: E402
from core.stdio_resident import codex_service_tier as st  # noqa: E402
from scripts import codex_fast  # noqa: E402


def _write_flag(path: Path, payload: dict[str, object]) -> None:
    _ = path.write_text(json.dumps(payload), encoding="utf-8")


def test_default_fast_all_disabled(tmp_path: Path) -> None:
    env = {st.FAST_FLAG_PATH_ENV: str(tmp_path / "codex-fast-flag.json")}
    assert store.read_live_fast_flag(env) == st.LiveFastFlagState()
    assert st.is_fast_all_enabled(env) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) == "fast"
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env) is None


def test_live_flag_enable_and_cache_refresh_without_restart(tmp_path: Path) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}

    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) == "fast"

    _write_flag(flag_path, {"fast_all": True})
    assert store.read_live_fast_flag(env) == st.LiveFastFlagState(fast_all=True, killswitch=False)
    assert st.is_fast_all_enabled(env) is True
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env) == "fast"
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) == "fast"


def test_live_flag_disable_restores_per_model_default(tmp_path: Path) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}

    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env) == "fast"

    _write_flag(flag_path, {"fast_all": False, "killswitch": False})
    assert st.is_fast_all_enabled(env) is False
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env) is None
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) == "fast"


def test_live_killswitch_and_killswitch_file_reset_warm_fsm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    monkeypatch.setenv(st.FAST_FLAG_PATH_ENV, str(flag_path))
    monkeypatch.delenv(st.SERVICE_TIER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(st.FAST_KILLSWITCH_PATH_ENV, raising=False)

    _write_flag(flag_path, {"fast_all": True, "killswitch": True})
    assert st.is_service_tier_enabled() is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra") is None
    assert st.resolve_codex_service_tier("gpt-6.1-sol") is None
    assert st.resolve_turn_wire_tier(
        None, "fast", model="gpt-6.1-terra", current_model="gpt-6.1-terra"
    ) == ("default", None)

    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    assert st.resolve_codex_service_tier("gpt-6.1-sol") == "fast"

    ks_file = tmp_path / "kill.switch"
    _ = ks_file.write_text("1", encoding="utf-8")
    monkeypatch.setenv(st.FAST_KILLSWITCH_PATH_ENV, str(ks_file))
    assert st.is_service_tier_enabled() is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra") is None
    assert st.resolve_codex_service_tier("gpt-6.1-sol") is None
    assert st.resolve_turn_wire_tier(
        None, "fast", model="gpt-6.1-sol", current_model="gpt-6.1-sol"
    ) == ("default", None)


def test_env_service_tier_disabled_beats_fast_all_and_flag_file(tmp_path: Path) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    env = {
        st.SERVICE_TIER_ENABLED_ENV: "0",
        st.FAST_ALL_ENV: "1",
        st.FAST_FLAG_PATH_ENV: str(flag_path),
    }
    assert st.is_service_tier_enabled(env) is False
    assert st.is_fast_all_enabled(env) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) is None
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env) is None


def test_corrupt_flag_json_fails_safe_to_default_policy(tmp_path: Path) -> None:
    flag_path = tmp_path / "codex-fast-flag.json"
    _ = flag_path.write_text("{not-valid-json", encoding="utf-8")
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}

    assert store.read_live_fast_flag(env) == st.LiveFastFlagState()
    assert st.is_service_tier_enabled(env) is True
    assert st.is_fast_all_enabled(env) is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) == "fast"
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env) is None


def test_cli_codex_fast_lifecycle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    flag_path = tmp_path / "state" / "codex-fast-flag.json"
    env = {st.FAST_FLAG_PATH_ENV: str(flag_path)}

    def _run(*cli_args: str) -> store.CodexFastStatus:
        assert codex_fast.main([*cli_args, "--flag-path", str(flag_path)]) == 0
        raw_obj = cast("object", json.loads(capsys.readouterr().out))
        assert isinstance(raw_obj, dict)
        raw = cast("dict[str, object]", raw_obj)
        return store.CodexFastStatus(
            fast_all=bool(raw["fast_all"]),
            killswitch=bool(raw["killswitch"]),
            service_tier_enabled=bool(raw["service_tier_enabled"]),
            flag_path=str(raw["flag_path"]),
        )

    s0 = _run("status")
    assert flag_path.exists() is False
    assert s0 == store.CodexFastStatus(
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
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env) == "fast"

    s2 = _run("off")
    assert s2.fast_all is False
    assert s2.killswitch is False
    assert s2.service_tier_enabled is True
    assert st.resolve_codex_service_tier("gpt-6.1-sol", env=env) is None

    s3 = _run("kill")
    assert s3.fast_all is False
    assert s3.killswitch is True
    assert s3.service_tier_enabled is False
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) is None

    s4 = _run("unkill")
    assert s4.fast_all is False
    assert s4.killswitch is False
    assert s4.service_tier_enabled is True
    assert st.resolve_codex_service_tier("gpt-6.1-terra", env=env) == "fast"
