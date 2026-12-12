"""Runtime symlink allowlists apply to flat and nested private HOME trees."""
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from core.session_plane import zc_env_guard as guard


@pytest.fixture
def slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(guard, "_FORBIDDEN_ROOTS", frozenset[Path]())
    monkeypatch.setattr(guard, "DEFAULT_ZC_SLOTS_ROOT", tmp_path / "slots")
    monkeypatch.setattr(sys, "platform", "darwin")
    real_home = tmp_path / "real-home"
    (real_home / "Library" / "Keychains").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(real_home))
    return guard.allocate_zc_slot_home("slot", base_root=tmp_path / "slots")


def _runtime_link(home: Path, kind: str) -> Path:
    if kind == "qoder":
        target = home / ".qoder/logs/runs/ts"
        target.mkdir(parents=True)
        link = home / ".qoder/logs/latest"
    elif kind == "muse":
        target = Path.home() / "Library/Keychains"
        link = home / "home/Library/Keychains"
    else:
        target = home / "codex-bin"
        target.parent.mkdir(parents=True, exist_ok=True)
        _ = target.write_text("binary", encoding="utf-8")
        link = home / ".codex/tmp/arg0-test/codex-arg0ABC/apply_patch"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target, target_is_directory=kind != "codex")
    return link


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("kind", ["qoder", "muse", "codex"])
def test_runtime_links_allow_flat_and_nested_home(slot: Path, nested: bool, kind: str) -> None:
    home = slot / "home/zc-test" if nested else slot
    _ = _runtime_link(home, kind)
    assert guard.verify_zc_slot_home(slot) == (True, "ok")


def test_nested_combined_runtime_links(slot: Path) -> None:
    for kind in ("qoder", "muse", "codex"):
        _ = _runtime_link(slot / "home/zc-test", kind)
    assert guard.verify_zc_slot_home(slot) == (True, "ok")


@pytest.mark.parametrize("kind", ["qoder", "muse", "codex"])
def test_nested_runtime_link_rejects_symlink_parent(slot: Path, kind: str) -> None:
    link = _runtime_link(slot / "home/zc-test", kind)
    parent = link.parent
    moved = parent.with_name(parent.name + "-real")
    _ = parent.rename(moved)
    parent.symlink_to(moved, target_is_directory=True)
    name = {"qoder": "qoder_logs", "muse": "muse_keychains", "codex": "codex_arg0"}[kind]
    predicate = cast(Callable[[Path, Path], bool], getattr(guard, f"_is_allowed_{name}_symlink"))
    assert predicate(link, slot) is False
    assert guard.verify_zc_slot_home(slot) == (False, "symlink_detected")


@pytest.mark.parametrize("kind", ["qoder", "muse", "codex"])
def test_nested_runtime_link_rejects_extra_suffix_segment(slot: Path, kind: str) -> None:
    link = _runtime_link(slot / "home/zc-test", kind)
    target = link.resolve()
    link.unlink()
    extra = link.parent / "extra" / link.name
    extra.parent.mkdir()
    extra.symlink_to(target, target_is_directory=kind != "codex")
    assert guard.verify_zc_slot_home(slot) == (False, "symlink_detected")


@pytest.mark.parametrize("target_kind", ["outside", "deep", "file"])
def test_nested_latest_rejects_invalid_target(slot: Path, target_kind: str) -> None:
    link = _runtime_link(slot / "home/zc-test", "qoder")
    target = {"outside": slot / "outside", "deep": link.parent / "runs/ts/deep", "file": link.parent / "runs/file"}[target_kind]
    if target_kind == "file":
        _ = target.write_text("log", encoding="utf-8")
    else:
        target.mkdir(parents=True)
    link.unlink()
    link.symlink_to(target)
    assert guard.verify_zc_slot_home(slot) == (False, "symlink_detected")
