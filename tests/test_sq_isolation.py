"""Изоляция зеркала карантина без HTTP-фасада и утечек между тестами."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from typing import TypedDict, cast

import pytest

from core.quarantine_cache_sync import mirror_quarantine
from core.sq_cache_lock import LockedCacheMirror
from core.sq_cache_projection import CacheProjectionDelta
from core.quarantine_machine import QuarantineConfig
from core.quarantine_v2_adapter import QuarantineV2Settings, QuarantineV2Tracker
from sq_test_support import SHARED_CACHE, SqPaths, sq_isolation as sq_isolation

_SHARED_CACHE = Path("/tmp/cli-agent-bridge-429-cache.json")
_NOW = 1_750_000_000.0


class _CacheEntry(TypedDict):
    """Поля зеркала, проверяемые регрессиями изоляции."""

    reason: str
    expires_at: float


def _shared_snapshot() -> tuple[int, bytes] | None:
    """Сохраняет время изменения и байты общего кэша, не создавая его."""
    if not _SHARED_CACHE.exists():
        return None
    return _SHARED_CACHE.stat().st_mtime_ns, _SHARED_CACHE.read_bytes()


@pytest.fixture(autouse=True)
def _shared_cache_untouched(sq_isolation: SqPaths) -> Generator[None, None, None]:
    """Ни прямые вызовы, ни дочерние прогоны не меняют общий кэш."""
    before = _shared_snapshot()
    yield
    assert _shared_snapshot() == before


def _publish_quarantine(tmp_path: Path, source: str) -> None:
    """Публикует карантин через зеркало либо QUOTA-событие реального трекера."""
    server_before = sys.modules.get("server")
    if source == "mirror":
        mirror_quarantine(
            "sq-model|custom", {"state": "QUARANTINE", "quarantine_until": _NOW + 120},
            _NOW, "enforcing",
        )
    else:
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        hard_exclude = state_dir / "hard-exclude.json"
        _ = hard_exclude.write_text('{"version": 1, "entries": {}}', encoding="utf-8")
        settings = QuarantineV2Settings(
            state_dir=state_dir, hard_exclude_path=hard_exclude, model_notes_path=None,
            default_transport="custom", tick_interval_s=1.0, gc_interval_s=10.0,
            cfg=QuarantineConfig(MODE="enforcing"),
        )
        tracker = QuarantineV2Tracker(settings, clock=lambda: _NOW)
        penalized, _, until = tracker.record_start_failure("sq-model", "quota", 120)
        assert penalized and until > _NOW
        assert tracker.get_model_status("sq-model")["state"] == "QUARANTINE"
    assert sys.modules.get("server") is server_before


def _assert_isolated_cache(tmp_path: Path, source: str) -> None:
    """Проверяет безусловный путь фикстуры и фактическую запись в него."""
    path = tmp_path / "quota.json"
    assert os.environ["BRIDGE_QUOTA_CACHE_PATH"] == str(path)
    assert not path.exists()
    _publish_quarantine(tmp_path, source)
    entry = cast(_CacheEntry, json.loads(path.read_text(encoding="utf-8"))["sq-model@custom"])
    assert entry["reason"] == "quarantine_v2"
    assert entry["expires_at"] > _NOW


@pytest.mark.parametrize("source", ["mirror", "tracker"])
def test_default_before_override(tmp_path: Path, source: str) -> None:
    """Свежий тест получает свой путь, включая запуск после override в обратном порядке."""
    _assert_isolated_cache(tmp_path, source)


@pytest.mark.parametrize("source", ["mirror", "tracker"])
def test_explicit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    """Явный путь теста имеет приоритет; стандартный файл фикстуры не создаётся."""
    default_path = tmp_path / "quota.json"
    assert os.environ["BRIDGE_QUOTA_CACHE_PATH"] == str(default_path)
    custom_path = tmp_path / "custom-quota.json"
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(custom_path))
    _publish_quarantine(tmp_path, source)
    entry = cast(_CacheEntry, json.loads(custom_path.read_text(encoding="utf-8"))["sq-model@custom"])
    assert entry["reason"] == "quarantine_v2"
    assert entry["expires_at"] > _NOW
    assert not default_path.exists()


@pytest.mark.parametrize("source", ["mirror", "tracker"])
def test_default_after_override(tmp_path: Path, source: str) -> None:
    """Следующий тест не наследует явно переопределённый путь предыдущего."""
    _assert_isolated_cache(tmp_path, source)


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
def test_isolation_order_without_server(tmp_path: Path, reverse: bool) -> None:
    """Оба порядка проверяются настоящими autouse-фикстурами без загрузки server."""
    names = ["test_default_before_override", "test_explicit_override", "test_default_after_override"]
    if reverse:
        names.reverse()
    nodes = [f"{Path(__file__).resolve()}::{name}" for name in names]
    script = (
        "import sys, pytest; assert 'server' not in sys.modules; "
        "result = pytest.main(sys.argv[1:]); "
        "assert 'server' not in sys.modules; raise SystemExit(result)"
    )
    env = dict(os.environ, BRIDGE_QUOTA_CACHE_PATH=str(tmp_path / "inherited-quota.json"),
               BRIDGE_SQ_CHECKPOINT_PATH=str(tmp_path / "inherited-checkpoint.json"),
               BRIDGE_DYNAMIC_CONFIG_PATH=str(tmp_path / "inherited-config.json"))
    result = subprocess.run(
        [sys.executable, "-c", script, "-q", "-p", "no:cacheprovider", *nodes],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "6 passed" in result.stdout
    assert not (tmp_path / "inherited-quota.json").exists()


@pytest.mark.parametrize("operation", ["open", "os_open", "replace", "rename"])
def test_shared_cache_writes_rejected_before_io(tmp_path: Path, operation: str) -> None:
    """VER-010: publication and write-capable access fail before touching shared data."""
    alias = tmp_path / "shared-alias.json"
    alias.symlink_to(SHARED_CACHE)
    source = tmp_path / "pending.json"
    source.write_text("{}", encoding="utf-8")
    with pytest.raises(AssertionError, match="SQ shared-cache write forbidden"):
        if operation == "open":
            with alias.open("w"):
                pass
        elif operation == "os_open":
            os.close(os.open(alias, os.O_WRONLY | os.O_CREAT, 0o600))
        elif operation == "replace":
            os.replace(source, alias)
        else:
            os.rename(source, alias)
    assert source.read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize("metadata", [{}, {"quarantine_version": 17}])
@pytest.mark.parametrize("action", ["set", "clear"])
def test_legacy_projection_migration_preserves_quota(
    tmp_path: Path, metadata: dict[str, int], action: str,
) -> None:
    """VER-008: legacy SQ projections migrate while unrelated quota remains intact."""
    path = tmp_path / "quota.json"
    unrelated = {"reason": "quota", "expires_at": 999.0}
    path.write_text(json.dumps({
        "legacy": {"reason": "quarantine_v2", "expires_at": 999.0, **metadata},
        "unrelated": unrelated,
    }), encoding="utf-8")
    mirror = LockedCacheMirror(path)
    delta = CacheProjectionDelta("legacy", action, 999.0, "boot", 1, 0)
    assert mirror.apply_deltas((delta,), 1.0).applied == 1
    assert mirror.read_active(1.0)["unrelated"] == unrelated
    assert ("legacy" in mirror.read_active(1.0)) is (action == "set")
    protected = CacheProjectionDelta("unrelated", action, 999.0, "boot", 1, 0)
    result = mirror.apply_deltas((protected,), 1.0)
    assert (result.applied, result.rejected) == (1, 0)
    assert mirror.read_active(1.0)["unrelated"] == unrelated
    # A2. При равных сроках read_active показывает квоту, а SQ хранит свой stamp отдельно.
    raw = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    assert raw["unrelated"] == unrelated
    expected: dict[str, object] = {"mirror_boot_id": "boot", "mirror_epoch": 1, "mirror_version": 0}
    if action == "set":
        expected.update(reason="sliding_quarantine", expires_at=999.0)
    assert cast(dict[str, object], raw["_sq_overlays"])["unrelated"] == expected
