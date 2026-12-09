"""Регрессионные тесты автоуборки Zero-Canon слотов (`zc-slots`): Q4."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core import hub_shutdown_hooks
from core.session_plane import zc_env_guard
from core.stdio_resident import process_pool
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_pool import ResidentProcessPool, _SlotEntry
from core.stdio_resident.types import SlotAffinityKey, SlotState


def _slot_key(name: str) -> SlotAffinityKey:
    return SlotAffinityKey(
        owner_hash=f"owner-{name}",
        chat_key=f"chat-{name}",
        backend_id="qoder-acp",
        model="step-5",
        effort="low",
        cwd_norm="/work",
    )


def test_reap_quarantined_slots_cleans_up_zc_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Мёртвый карантинный слот после гибели PGID обязан удалять свой `zc_home_root`."""
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", set())
    slots_root = tmp_path / "zc-slots"
    monkeypatch.setattr(zc_env_guard, "DEFAULT_ZC_SLOTS_ROOT", slots_root)
    home = zc_env_guard.allocate_zc_slot_home("zc-qoder-quarantine-1", base_root=slots_root)
    (home / "payload.bin").write_bytes(b"stale-data")

    pool = ResidentProcessPool(StdioPoolConfig(enabled=True))
    fake_handle: Any = SimpleNamespace(_pgid=999999, pid=999999, _pgid_dead=False)
    entry = _SlotEntry(
        slot_id="slot-q-1",
        affinity_key=_slot_key("q1"),
        handle=fake_handle,
        state=SlotState.CLOSED,
        last_used_mono=time.monotonic(),
        dead=True,
        zc_home_root=str(home),
    )
    pool._slots[entry.slot_id] = entry  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(process_pool, "is_pgid_alive", lambda _pgid: False)

    pool._reap_quarantined_slots()  # pyright: ignore[reportPrivateUsage]

    assert entry.slot_id not in pool._slots  # pyright: ignore[reportPrivateUsage]
    assert fake_handle._pgid_dead is True
    assert not home.exists()
    assert not (slots_root / "zc-qoder-quarantine-1").exists()


def test_sweep_orphan_zc_slots_removes_stale_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Стартовая уборка удаляет только устаревшие `zc-*`, не трогая свежие, ключ и симлинки."""
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", set())
    slots_root = tmp_path / "zc-slots"
    stale_home = zc_env_guard.allocate_zc_slot_home("zc-stale-1", base_root=slots_root)
    (stale_home / "blob.bin").write_bytes(b"old")
    fresh_home = zc_env_guard.allocate_zc_slot_home("zc-fresh-1", base_root=slots_root)
    (fresh_home / "blob.bin").write_bytes(b"new")

    key_file = slots_root / "internal_directive.key"
    key_file.write_bytes(b"k" * 32)
    outside = tmp_path / "outside-target"
    outside.mkdir()
    symlink_slot = slots_root / "zc-symlink-trap"
    symlink_slot.symlink_to(outside)

    now_ts = time.time()
    old_ts = now_ts - 1200.0
    os.utime(stale_home, (old_ts, old_ts))
    os.utime(stale_home.parent, (old_ts, old_ts))

    swept = zc_env_guard.sweep_orphan_zc_slots(
        base_root=slots_root, stale_age_s=600.0, now=now_ts
    )

    assert swept == 1
    assert not (slots_root / "zc-stale-1").exists()
    assert (slots_root / "zc-fresh-1").exists()
    assert key_file.exists()
    assert symlink_slot.is_symlink()
    assert outside.exists()


def test_reap_hub_startup_artifacts_invokes_zc_slots_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`reap_hub_startup_artifacts()` объединяет уборку `turn-*` и `zc-*`."""
    monkeypatch.setattr(hub_shutdown_hooks, "sweep_orphan_sandboxes", lambda _d: 2)
    monkeypatch.setattr(hub_shutdown_hooks, "sweep_orphan_zc_slots", lambda: 5)

    assert hub_shutdown_hooks.reap_hub_startup_artifacts() == 7
