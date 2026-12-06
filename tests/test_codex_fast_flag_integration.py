"""Integration and DAG tests for restart-free Codex `fast` live flag, driver, and CLI."""

from __future__ import annotations

import ast
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.stdio_resident import codex_fast_flag_store as store  # noqa: E402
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

    def _encode_params(turn_id: str) -> dict[str, object]:
        frame = cast("dict[str, object]", json.loads(driver.encode_turn(turn_id, {"model": "gpt-6.1-sol", "env": env}).decode("utf-8")))
        return cast("dict[str, object]", frame["params"])

    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    assert _encode_params("t1")["serviceTier"] == "fast"
    assert driver.perform_turn_teardown(handle, {}) is True

    _write_flag(flag_path, {"fast_all": False, "killswitch": False})
    assert _encode_params("t2")["serviceTier"] == "default"
    assert driver.perform_turn_teardown(handle, {}) is True

    _write_flag(flag_path, {"fast_all": True, "killswitch": False})
    assert _encode_params("t3")["serviceTier"] == "fast"
    assert driver.perform_turn_teardown(handle, {}) is True

    _write_flag(flag_path, {"fast_all": False, "killswitch": True})
    assert _encode_params("t4")["serviceTier"] == "default"


def test_cli_codex_fast_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in (
        "BRIDGE_STATE_DIR",
        st.FAST_FLAG_PATH_ENV,
        st.FAST_KILLSWITCH_PATH_ENV,
        st.SERVICE_TIER_ENABLED_ENV,
        st.FAST_ALL_ENV,
    ):
        monkeypatch.delenv(key, raising=False)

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


def test_ast_dag_layer_boundaries() -> None:
    def _imports(rel: str) -> set[str]:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(part for alias in node.names for part in alias.name.split("."))
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.update(node.module.split("."))
                imported.update(alias.name.split(".")[0] for alias in node.names)
        return imported

    assert "codex_service_tier" not in _imports("scripts/codex_fast.py")
    forbidden_l0 = {"codex_fast_flag_store", "pathlib", "json"}
    for rel in ("core/stdio_resident/codex_service_tier.py", "core/stdio_resident/codex_protocol_fsm.py"):
        assert not (_imports(rel) & forbidden_l0), f"{rel} imported forbidden modules"
