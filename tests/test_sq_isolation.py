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
from core.quarantine_machine import QuarantineConfig
from core.quarantine_v2_adapter import QuarantineV2Settings, QuarantineV2Tracker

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
def _shared_cache_untouched() -> Generator[None, None, None]:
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
    env = dict(os.environ, BRIDGE_QUOTA_CACHE_PATH=str(tmp_path / "inherited-quota.json"))
    result = subprocess.run(
        [sys.executable, "-c", script, "-q", "-p", "no:cacheprovider", *nodes],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "6 passed" in result.stdout
    assert not (tmp_path / "inherited-quota.json").exists()
