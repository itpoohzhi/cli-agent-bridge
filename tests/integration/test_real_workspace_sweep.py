"""W15 CLM-06/OPEN-05/OPEN-07: real workspace sweep isolation & collision STOP gates.

Verifies across both profiles (`hub`, `agy`) and both directions (`blue -> green`,
`green -> blue`) that the real AGY workspace sweep and lifecycle cleanup against the
old generation delete 0 foreign files in the active generation workspace, and that
`validate_generation_pair` / `preflight` block with `STOP` on shared or nested
writable workspaces or `BRIDGE_STATE_DIR`.
"""
from __future__ import annotations

from collections.abc import Sequence
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import sys
import time
from typing import Any, Final

import pytest

from core.bridge_env_schema import BridgeProfileName
from core.bridge_layout import default_profile_layout
from deploy.generation_invariants import (GenerationPairSide, PairInvariantError, validate_generation_pair)
from deploy.rollout_checks import preflight
from deploy.rollout_model import PROFILES, Generation, RolloutError, generation

REPO: Final[Path] = Path(__file__).resolve().parents[2]
PROFILES_LIST: Final[tuple[BridgeProfileName, ...]] = ("hub", "agy")
DIRECTIONS: Final[tuple[tuple[str, str], ...]] = (("blue", "green"), ("green", "blue"))


def _write_common_env(path: Path, profile: BridgeProfileName, ledger_path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = {
        "BRIDGE_OPERATION_LEDGER_PATH": str(ledger_path),
        "BRIDGE_DURABLE_RETRY_LEDGER": "false",
        "BRIDGE_EXIT_TIMEOUT_S": "300" if profile == "hub" else "180",
    }
    path.write_text("\n".join(f"{k}={json.dumps(v)}" for k, v in sorted(entries.items())) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _build_generation_plist(
    root: Path, profile: BridgeProfileName, color: str, common_env: Path, *,
    workspace: Path, state_dir: Path, clean_home: Path, port: int,
) -> Path:
    service = PROFILES[profile]
    release = root / f"{profile}-{color}-release"
    bridge_root = release / service.release_subpath
    entrypoint = bridge_root / service.entrypoint_name
    entrypoint.parent.mkdir(parents=True, exist_ok=True)
    entrypoint.write_text("#!/bin/bash\n", encoding="utf-8")
    for directory in (workspace, state_dir, clean_home, bridge_root / "logs"):
        directory.mkdir(parents=True, exist_ok=True)
    timeout = 300 if profile == "hub" else 180
    env: dict[str, str] = {"BRIDGE_COMMON_ENV_FILE": str(common_env), "BRIDGE_EXIT_TIMEOUT_S": str(timeout)}
    if profile == "hub":
        env.update({
            "BRIDGE_PORT": str(port), "BRIDGE_STATE_DIR": str(state_dir),
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DYNAMIC_CONFIG_PATH": str(root / "dynamic" / f"{profile}-{color}.json"),
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
        })
        working_dir = release
    else:
        env.update({
            "AGY_BRIDGE_PORT": str(port), "AGY_BRIDGE_WORKSPACE": str(workspace),
            "AGY_WORKSPACE": str(workspace), "AGY_BRIDGE_ROOT": str(bridge_root),
            "AGY_BRIDGE_CLEAN_HOME": str(clean_home),
            "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(root / "dynamic" / f"{profile}-{color}.json"),
        })
        working_dir = workspace
    plist_path = root / f"{profile}-{color}.plist"
    plist_path.write_bytes(plistlib.dumps({
        "Label": f"com.user.dsh-{profile}-generation.{color}", "ExitTimeOut": timeout,
        "EnvironmentVariables": env, "WorkingDirectory": str(working_dir),
        "ProgramArguments": ["/bin/bash", str(entrypoint)],
        "StandardOutPath": str(bridge_root / "logs" / "bridge.out"),
        "StandardErrorPath": str(bridge_root / "logs" / "bridge.err"),
    }))
    return plist_path


def _load_agy_server(name: str, monkeypatch: pytest.MonkeyPatch, workspace: Path, clean_home: Path) -> Any:
    monkeypatch.setenv("AGY_BRIDGE_KEY", "w15-sweep-secret")
    monkeypatch.setenv("AGY_BRIDGE_WORKSPACE", str(workspace))
    monkeypatch.setenv("AGY_WORKSPACE", str(workspace))
    monkeypatch.setenv("AGY_BRIDGE_CLEAN_HOME", str(clean_home))
    monkeypatch.delenv("AGY_BRIDGE_SESSIONS_FILE", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location(name, REPO / "bridges" / "agy-bridge" / "server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()
    }


def _age_tree(directory: Path, age_s: float) -> None:
    old_ts = time.time() - age_s
    for path in sorted(directory.rglob("*"), reverse=True):
        os.utime(path, (old_ts, old_ts))
    os.utime(directory, (old_ts, old_ts))


def _seed_generation_workspace(workspace: Path, *, tag: str, age_s: float) -> None:
    (workspace / "state").mkdir(parents=True, exist_ok=True)
    (workspace / "state" / "sessions.json").write_text(json.dumps({"version": 1, "sessions": [{"tag": tag}]}), encoding="utf-8")
    (workspace / "staged").mkdir(parents=True, exist_ok=True)
    (workspace / "staged" / "runtime-receipt.json").write_text(json.dumps({"generation": tag}), encoding="utf-8")
    for prefix, fname, payload in (
        ("img", "upload.png", b"\x89PNG\r\n\x1a\n" + tag.encode()),
        ("run", "artifact.json", json.dumps({"run": tag}).encode()),
    ):
        art_dir = workspace / f"{prefix}-{tag}-001"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / fname).write_bytes(payload)
        _age_tree(art_dir, age_s)


def _make_runner() -> tuple[list[tuple[str, ...]], Any]:
    calls: list[tuple[str, ...]] = []

    def runner(argv: Sequence[str], timeout: float) -> str:
        assert timeout > 0
        calls.append(tuple(argv))
        if argv[0] == "git" and "--show-toplevel" in argv:
            return str(Path(argv[2]).resolve()) + "\n"
        raise AssertionError(f"unexpected command during preflight: {argv!r}")

    return calls, runner


def _pair_side(profile: BridgeProfileName, item: Generation) -> GenerationPairSide:
    assert item.effective is not None
    working_dir = item.writes[2] if len(item.writes) >= 3 else item.workspace
    return GenerationPairSide(
        label=item.label, profile=profile, release=str(item.release), working_dir=str(working_dir),
        workspace=str(item.workspace), state_dir=str(item.state),
        writes=tuple(str(p) for p in item.writes), effective=item.effective,
    )


@pytest.mark.parametrize("profile", PROFILES_LIST)
@pytest.mark.parametrize(("old_color", "new_color"), DIRECTIONS)
def test_real_workspace_sweep_deletes_zero_foreign_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: BridgeProfileName, old_color: str, new_color: str,
) -> None:
    root = tmp_path.resolve()
    layout = default_profile_layout(profile, shared_root=str(root / "_shared"), blue_root=str(root / "blue"), green_root=str(root / "green"))
    common_env = _write_common_env(Path(layout.common_env_path), profile, Path(layout.operation_ledger_path))
    blue_p = _build_generation_plist(
        root, profile, "blue", common_env, workspace=Path(layout.blue_workspace),
        state_dir=Path(layout.blue_state_dir), clean_home=root / "blue" / "clean-home",
        port=19882 if profile == "hub" else 19887,
    )
    green_p = _build_generation_plist(
        root, profile, "green", common_env, workspace=Path(layout.green_workspace),
        state_dir=Path(layout.green_state_dir), clean_home=root / "green" / "clean-home",
        port=19883 if profile == "hub" else 19888,
    )
    gens = {"blue": generation(blue_p, PROFILES[profile]), "green": generation(green_p, PROFILES[profile])}
    calls, runner = _make_runner()
    preflight(PROFILES[profile], gens[old_color], gens[new_color], runner, 5.0, 0.0)
    assert not any(cmd[0] == "launchctl" for cmd in calls)

    old_ws, new_ws = gens[old_color].workspace, gens[new_color].workspace
    _seed_generation_workspace(old_ws, tag=old_color, age_s=7200.0)
    _seed_generation_workspace(new_ws, tag=new_color, age_s=7200.0)
    (old_ws / "img-escape-link").symlink_to(new_ws / f"img-{new_color}-001")
    (old_ws / "run-escape-link").symlink_to(new_ws)
    before_new = _snapshot_tree(new_ws)
    assert {"state/sessions.json", f"img-{new_color}-001/upload.png", f"run-{new_color}-001/artifact.json"} <= set(before_new)

    old_mod = _load_agy_server(f"agy_sweep_{profile}_{old_color}_to_{new_color}", monkeypatch, old_ws, root / old_color / "clean-home")
    try:
        removed_imgs = old_mod._sweep_workspace(cutoff_s=60.0)
        old_mod._lifecycle_cleanup()
    finally:
        old_mod._lifecycle_cleanup()

    assert removed_imgs == 1
    assert not (old_ws / f"img-{old_color}-001").exists()
    assert not (old_ws / f"run-{old_color}-001").exists()
    assert _snapshot_tree(new_ws) == before_new


@pytest.mark.parametrize("profile", PROFILES_LIST)
@pytest.mark.parametrize("collision", ("shared_ws", "nested_ws", "shared_state", "nested_state"))
def test_shared_or_nested_workspace_or_state_dir_blocks_with_stop(
    tmp_path: Path, profile: BridgeProfileName, collision: str,
) -> None:
    root = tmp_path.resolve()
    layout = default_profile_layout(profile, shared_root=str(root / "_shared"), blue_root=str(root / "blue"), green_root=str(root / "green"))
    common_env = _write_common_env(Path(layout.common_env_path), profile, Path(layout.operation_ledger_path))
    blue_ws, blue_state = Path(layout.blue_workspace), Path(layout.blue_state_dir)
    green_ws, green_state = Path(layout.green_workspace), Path(layout.green_state_dir)
    if collision == "shared_ws":
        green_ws = blue_ws
    elif collision == "nested_ws":
        green_ws = blue_ws / "nested"
    elif collision == "shared_state":
        green_state = blue_state
    else:
        green_state = blue_state / "nested"

    blue_gen = generation(_build_generation_plist(
        root, profile, "blue", common_env, workspace=blue_ws, state_dir=blue_state,
        clean_home=root / "blue" / "clean-home", port=19882 if profile == "hub" else 19887,
    ), PROFILES[profile])
    green_gen = generation(_build_generation_plist(
        root, profile, "green", common_env, workspace=green_ws, state_dir=green_state,
        clean_home=root / "green" / "clean-home", port=19883 if profile == "hub" else 19888,
    ), PROFILES[profile])
    if profile == "agy" and collision.endswith("state"):
        blue_gen, green_gen = blue_gen._replace(state=blue_state.resolve()), green_gen._replace(state=green_state.resolve())

    expected_code = "WORKSPACE_COLLISION" if collision.endswith("ws") else "STATE_DIR_COLLISION"
    with pytest.raises(PairInvariantError) as pair_exc:
        validate_generation_pair(_pair_side(profile, blue_gen), _pair_side(profile, green_gen))
    assert pair_exc.value.code == expected_code

    calls, runner = _make_runner()
    with pytest.raises(RolloutError) as preflight_exc:
        preflight(PROFILES[profile], blue_gen, green_gen, runner, 5.0, 0.0)
    assert str(preflight_exc.value).startswith(f"STOP: {expected_code}:")
    assert calls == []
