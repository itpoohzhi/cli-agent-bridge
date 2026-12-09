"""Регрессионные тесты автоуборки Zero-Canon слотов (`zc-slots`, Q4) и legacy-паритета `stdio_resident` (C6)."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from adapters import ADAPTER_KINDS
from core import hub_shutdown_hooks
from core.backend_adapter import backend_entry_error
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


def _age_tree(root: Path, ts: float) -> None:
    for current, dirs, files in os.walk(root, topdown=False, followlinks=False):
        cur = Path(current)
        for name in (*files, *dirs):
            os.utime(cur / name, (ts, ts), follow_symlinks=False)
        os.utime(cur, (ts, ts), follow_symlinks=False)


def test_reap_quarantined_slots_cleans_up_zc_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Мёртвый карантинный слот после гибели PGID обязан удалять свой `zc_home_root` и `.owner.json`."""
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", set())
    slots_root = tmp_path / "zc-slots"
    monkeypatch.setattr(zc_env_guard, "DEFAULT_ZC_SLOTS_ROOT", slots_root)
    home = zc_env_guard.allocate_zc_slot_home("zc-qoder-quarantine-1", base_root=slots_root)
    (home / "payload.bin").write_bytes(b"stale-data")
    assert (slots_root / "zc-qoder-quarantine-1" / ".owner.json").exists()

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
    assert slots_root.exists()


def test_sweep_orphan_zc_slots_preserves_live_owner_and_recent_nested_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Стартовая уборка удаляет только устаревшие слоты с мёртвым владельцем и старым поддеревом."""
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", set())
    slots_root = tmp_path / "zc-slots"

    # 1. Осиротевший слот с мёртвым владельцем -> должен быть удалён.
    dead_home = zc_env_guard.allocate_zc_slot_home("zc-dead-stale", base_root=slots_root)
    (dead_home / "blob.bin").write_bytes(b"old")
    zc_env_guard.record_zc_slot_owner(
        dead_home.parent, hub_pid=999999, slot_pgid=999998, base_root=slots_root
    )

    # 2. Живой слот старше 600 с (текущий PID жив) -> ОБЯЗАН сохраниться.
    live_home = zc_env_guard.allocate_zc_slot_home("zc-live-old", base_root=slots_root)
    (live_home / "session.db").write_bytes(b"active")

    # 3. Слот без живого владельца, но со свежим вложенным файлом -> ОБЯЗАН сохраниться.
    nested_home = zc_env_guard.allocate_zc_slot_home("zc-nested-fresh", base_root=slots_root)
    nested_dir = nested_home / "sub"
    nested_dir.mkdir()
    nested_file = nested_dir / "active.log"
    nested_file.write_bytes(b"writing")
    zc_env_guard.record_zc_slot_owner(
        nested_home.parent, hub_pid=999997, base_root=slots_root
    )

    # 4. Свежий слот без живого владельца -> ОБЯЗАН сохраниться.
    fresh_home = zc_env_guard.allocate_zc_slot_home("zc-fresh-1", base_root=slots_root)
    zc_env_guard.record_zc_slot_owner(
        fresh_home.parent, hub_pid=999996, base_root=slots_root
    )

    key_file = slots_root / "internal_directive.key"
    key_file.write_bytes(b"k" * 32)
    outside = tmp_path / "outside-target"
    outside.mkdir()
    symlink_slot = slots_root / "zc-symlink-trap"
    symlink_slot.symlink_to(outside)

    now_ts = time.time()
    old_ts = now_ts - 3600.0
    _age_tree(dead_home.parent, old_ts)
    _age_tree(live_home.parent, old_ts)
    _age_tree(nested_home.parent, old_ts)
    os.utime(nested_file, (now_ts - 10.0, now_ts - 10.0))

    monkeypatch.setattr(zc_env_guard, "_is_pid_alive", lambda pid: pid == os.getpid())
    monkeypatch.setattr(zc_env_guard, "_is_pgid_alive", lambda _pgid: False)

    swept = zc_env_guard.sweep_orphan_zc_slots(
        base_root=slots_root, stale_age_s=600.0, now=now_ts
    )

    assert swept == 1
    assert not (slots_root / "zc-dead-stale").exists()
    assert (slots_root / "zc-live-old").exists()
    assert (slots_root / "zc-nested-fresh").exists()
    assert (slots_root / "zc-fresh-1").exists()
    assert key_file.exists()
    assert symlink_slot.is_symlink()
    assert outside.exists()


@pytest.mark.parametrize(
    ("stale_age_s", "env_val"),
    [
        (0.0, None),
        (-1.0, None),
        (float("nan"), None),
        (float("inf"), None),
        (None, "0"),
        (None, "-10"),
        (None, "nan"),
        (None, "inf"),
    ],
)
def test_sweep_orphan_zc_slots_zero_and_negative_disable_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stale_age_s: float | None,
    env_val: str | None,
) -> None:
    """`stale_age_s <= 0` и `BRIDGE_ZC_ORPHAN_STALE_AGE_S <= 0` отключают уборку (kill-switch)."""
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", set())
    slots_root = tmp_path / "zc-slots"
    stale_home = zc_env_guard.allocate_zc_slot_home("zc-kill-switch-1", base_root=slots_root)
    zc_env_guard.record_zc_slot_owner(
        stale_home.parent, hub_pid=999999, base_root=slots_root
    )
    now_ts = time.time()
    _age_tree(stale_home.parent, now_ts - 7200.0)
    monkeypatch.setattr(zc_env_guard, "_is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(zc_env_guard, "_is_pgid_alive", lambda _pgid: False)

    env = {"BRIDGE_ZC_ORPHAN_STALE_AGE_S": env_val} if env_val is not None else {}
    swept = zc_env_guard.sweep_orphan_zc_slots(
        base_root=slots_root, stale_age_s=stale_age_s, now=now_ts, environ=env
    )

    assert swept == 0
    assert (slots_root / "zc-kill-switch-1").exists()


def test_sweep_orphan_zc_slots_preserves_corrupt_owner_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Повреждённая схема `.owner.json` (`{}`, строковый/булевый/неположительный PID) обрабатывается fail-safe."""
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", set())
    slots_root = tmp_path / "zc-slots"
    now_ts = time.time()
    bad_payloads = [
        ("zc-bad-empty", "{}"),
        ("zc-bad-str", '{"hub_pid": "123"}'),
        ("zc-bad-bool", '{"hub_pid": true}'),
        ("zc-bad-zero", '{"slot_pgid": 0}'),
        ("zc-bad-json", "{not-json"),
    ]
    for name, raw in bad_payloads:
        home = zc_env_guard.allocate_zc_slot_home(name, base_root=slots_root)
        (home.parent / ".owner.json").write_text(raw, encoding="utf-8")
        _age_tree(home.parent, now_ts - 7200.0)

    monkeypatch.setattr(zc_env_guard, "_is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(zc_env_guard, "_is_pgid_alive", lambda _pgid: False)

    swept = zc_env_guard.sweep_orphan_zc_slots(
        base_root=slots_root, stale_age_s=600.0, now=now_ts
    )
    assert swept == 0
    for name, _ in bad_payloads:
        assert (slots_root / name).exists()


def test_sweep_orphan_zc_slots_rejects_forbidden_tmp_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Корень из `_FORBIDDEN_ROOTS` отклоняется `_checked_root` (0 удалений, жертва внутри корня цела)."""
    slots_root = tmp_path / "zc-slots-forbidden"
    victim = slots_root / "zc-should-survive"
    victim.mkdir(parents=True)
    now_ts = time.time()
    _age_tree(victim, now_ts - 7200.0)

    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", {slots_root.resolve()})
    assert (
        zc_env_guard.sweep_orphan_zc_slots(
            base_root=slots_root, stale_age_s=600.0, now=now_ts
        )
        == 0
    )
    assert victim.exists()


def test_backend_adapter_legacy_stdio_resident_options_parity() -> None:
    """Legacy-ветка (`constraints_enabled=False`) согласована с `KindConstraints` для `stdio_resident`."""
    base = {"kind": "stdio_resident", "enabled": True, "max_concurrent": 4, "wrapper": "echo"}
    assert backend_entry_error("opencode-resident", {**base, "options": {}}, ADAPTER_KINDS, constraints_enabled=False) == ""
    assert (
        backend_entry_error(
            "opencode-resident",
            {**base, "options": {"protocol": "opencode-acp", "step_dedup": "off"}},
            ADAPTER_KINDS,
            constraints_enabled=False,
        )
        == ""
    )
    assert (
        backend_entry_error(
            "opencode-resident",
            {**base, "options": {"protocol": ["unhashable"]}},
            ADAPTER_KINDS,
            constraints_enabled=False,
        )
        == "backend_protocol_invalid"
    )
    assert (
        backend_entry_error(
            "opencode-resident",
            {**base, "options": {"unknown_key": "x"}},
            ADAPTER_KINDS,
            constraints_enabled=False,
        )
        == "backend_options_invalid"
    )


def test_reap_hub_startup_artifacts_invokes_zc_slots_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`reap_hub_startup_artifacts()` объединяет уборку `turn-*` и `zc-*`."""
    monkeypatch.setattr(hub_shutdown_hooks, "sweep_orphan_sandboxes", lambda _d: 2)
    monkeypatch.setattr(hub_shutdown_hooks, "sweep_orphan_zc_slots", lambda: 5)

    assert hub_shutdown_hooks.reap_hub_startup_artifacts() == 7
