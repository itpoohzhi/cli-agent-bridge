"""L1/L2 тесты lazy stat RCU reload и диагностики затенения `AgyConfigResolver` (W02)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from adapters import agy_config
from adapters.agy_config import AGY_DYNAMIC_CONFIG_ENV, FLAG_LAZY_RELOAD, AgyConfigResolver
from core.lossless_delivery_capacity import resolve_limit_source


def _atomic_write_text(path: Path, content: str, seq: int = 0) -> None:
    """Атомарно заменяет файл с монотонно растущим `st_mtime_ns` (0 sleep)."""
    prev_ns = path.stat().st_mtime_ns if path.exists() else 0
    tmp = path.with_name(f".{path.name}.{threading.get_ident()}.{seq}.tmp")
    _ = tmp.write_text(content, encoding="utf-8")
    cur_ns = tmp.stat().st_mtime_ns
    if prev_ns and cur_ns <= prev_ns:
        bumped = prev_ns + 1_000_000
        os.utime(tmp, ns=(bumped, bumped))
    os.replace(tmp, path)


def _atomic_write_json(path: Path, payload: dict[str, object], seq: int = 0) -> None:
    """Атомарно записывает JSON-конфиг через `os.replace`."""
    _atomic_write_text(path, json.dumps(payload), seq=seq)


def _make_resolver(
    cfg_path: Path, extra_env: dict[str, str] | None = None
) -> AgyConfigResolver:
    env: dict[str, str] = {AGY_DYNAMIC_CONFIG_ENV: str(cfg_path)}
    if extra_env:
        env.update(extra_env)
    return AgyConfigResolver(cfg_path.parent, env=env)


def test_lazy_reload_disabled_by_default_keeps_snapshot_until_reload(tmp_path: Path) -> None:
    cfg_path = tmp_path / "dynamic_config.json"
    _atomic_write_json(cfg_path, {"lossless_max_chunks": 16}, seq=1)
    resolver = _make_resolver(cfg_path)
    assert resolver.snapshot().lossless.max_chunks == 16
    assert resolver.snapshot().revision == 1

    _atomic_write_json(cfg_path, {"lossless_max_chunks": 48}, seq=2)
    assert resolver.snapshot().lossless.max_chunks == 16
    assert resolver.snapshot().revision == 1

    outcome = resolver.reload()
    assert outcome.ok is True
    assert outcome.revision == 2
    assert resolver.snapshot().lossless.max_chunks == 48


def test_lazy_reload_enabled_tracks_atomic_replace_chain(tmp_path: Path) -> None:
    cfg_path = tmp_path / "dynamic_config.json"
    _atomic_write_json(cfg_path, {"lossless_max_chunks": 16}, seq=1)
    resolver = _make_resolver(cfg_path, {FLAG_LAZY_RELOAD: "true"})
    assert resolver.snapshot().lossless.max_chunks == 16
    assert resolver.snapshot().revision == 1
    assert resolver.snapshot().revision == 1

    _atomic_write_json(cfg_path, {"lossless_max_chunks": 32}, seq=2)
    snap_32 = resolver.snapshot()
    assert snap_32.lossless.max_chunks == 32
    assert snap_32.revision == 2

    _atomic_write_json(cfg_path, {"lossless_max_chunks": 64}, seq=3)
    snap_64 = resolver.snapshot()
    assert snap_64.lossless.max_chunks == 64
    assert snap_64.revision == 3


def test_lazy_reload_unchanged_stat_avoids_file_parse_and_background_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "dynamic_config.json"
    _atomic_write_json(cfg_path, {"lossless_max_chunks": 32}, seq=1)
    threads_before = threading.active_count()
    resolver = _make_resolver(cfg_path, {FLAG_LAZY_RELOAD: "true"})
    assert threading.active_count() == threads_before

    def _fail_read(_path: Path) -> dict[str, object]:
        raise AssertionError("file must not be parsed when stat signature is unchanged")

    monkeypatch.setattr(agy_config, "_read_json_file", _fail_read)
    for _ in range(10):
        snap = resolver.snapshot()
        assert snap.lossless.max_chunks == 32
        assert snap.revision == 1


def test_lazy_reload_corrupt_json_keeps_lkg_and_recovers(tmp_path: Path) -> None:
    cfg_path = tmp_path / "dynamic_config.json"
    _atomic_write_json(cfg_path, {"lossless_max_chunks": 32}, seq=1)
    resolver = _make_resolver(cfg_path, {FLAG_LAZY_RELOAD: "true"})
    assert resolver.snapshot().lossless.max_chunks == 32
    assert resolver.snapshot().revision == 1

    _atomic_write_text(cfg_path, "{corrupt json", seq=2)
    snap_after_corrupt = resolver.snapshot()
    assert snap_after_corrupt.lossless.max_chunks == 32
    assert snap_after_corrupt.revision == 1
    assert resolver.snapshot().revision == 1

    _atomic_write_json(cfg_path, {"lossless_max_chunks": 64}, seq=3)
    snap_recovered = resolver.snapshot()
    assert snap_recovered.lossless.max_chunks == 64
    assert snap_recovered.revision == 2


def test_limit_source_report_shadowed_and_unshadowed(tmp_path: Path) -> None:
    cfg_path = tmp_path / "dynamic_config.json"
    file_cfg: dict[str, object] = {"lossless_max_chunks": 64}
    _atomic_write_json(cfg_path, file_cfg, seq=1)

    env_shadow = {"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "16", FLAG_LAZY_RELOAD: "true"}
    resolver = _make_resolver(cfg_path, env_shadow)
    expected_src, expected_shadowed = resolve_limit_source(env_shadow, file_cfg)
    assert expected_shadowed is True
    report = resolver.limit_source_report()
    assert report == {
        "max_chunks": 16,
        "revision": 1,
        "source": expected_src,
        "shadowed": True,
    }

    clean_resolver = _make_resolver(cfg_path, {FLAG_LAZY_RELOAD: "true"})
    clean_report = clean_resolver.limit_source_report()
    assert clean_report["max_chunks"] == 64
    assert clean_report["revision"] == 1
    assert clean_report["shadowed"] is False
    assert isinstance(clean_report["source"], str) and bool(clean_report["source"])


def test_concurrent_readers_during_atomic_rewrites(tmp_path: Path) -> None:
    reader_count = 16
    reads_per_thread = 100
    writes_count = 20
    valid_values = frozenset(range(16, 16 + writes_count + 1))
    cfg_path = tmp_path / "dynamic_config.json"
    _atomic_write_json(cfg_path, {"lossless_max_chunks": 16}, seq=0)
    resolver = _make_resolver(cfg_path, {FLAG_LAZY_RELOAD: "true"})

    barrier = threading.Barrier(reader_count + 1)
    errors: list[BaseException] = []
    observed_counts: list[int] = []
    state_lock = threading.Lock()

    def _reader() -> None:
        try:
            barrier.wait(timeout=10.0)
            local_count = 0
            for _ in range(reads_per_thread):
                snap = resolver.snapshot()
                assert snap.lossless.max_chunks in valid_values
                assert snap.revision >= 1
                local_count += 1
            with state_lock:
                observed_counts.append(local_count)
        except BaseException as exc:  # noqa: BLE001
            with state_lock:
                errors.append(exc)

    def _writer() -> None:
        try:
            barrier.wait(timeout=10.0)
            for step in range(1, writes_count + 1):
                _atomic_write_json(cfg_path, {"lossless_max_chunks": 16 + step}, seq=step)
        except BaseException as exc:  # noqa: BLE001
            with state_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_reader) for _ in range(reader_count)]
    threads.append(threading.Thread(target=_writer))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30.0)
        assert not thread.is_alive()

    assert not errors
    assert sum(observed_counts) == reader_count * reads_per_thread
    assert resolver.snapshot().lossless.max_chunks == 16 + writes_count
