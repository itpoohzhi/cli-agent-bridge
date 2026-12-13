"""AC-тесты изолированного индексатора сессий W08."""

from __future__ import annotations

import io
import json
import sqlite3
import stat
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import threading
import time
from pathlib import Path
from typing import BinaryIO

from core.session_index import SessionIndexStore, SessionIndexWorker
from core.telemetry_config import TelemetryRuntimeConfig

CANARY_PROMPT = "CANARY_PROMPT"
CANARY_SECRET = "sk-CANARY"
CANARY_OUTSIDE = "CANARY_OUTSIDE"
PAYLOAD = (
    json.dumps(
        {
            "session_id": "session-1",
            "ts_epoch": 100.0,
            "is_error": True,
            "message": {"role": "user", "content": CANARY_PROMPT},
            "apiKey": CANARY_SECRET,
        }
    )
    + "\n"
).encode()


def make_cfg(tmp_path: Path, *, enabled: bool = True) -> TelemetryRuntimeConfig:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    return TelemetryRuntimeConfig(
        session_index_enabled=enabled,
        sessions_dir=str(sessions),
        session_index_db_path=str(tmp_path / "index" / "session_index.sqlite3"),
        session_index_interval_s=0.01,
    )


def write_session(root: Path, name: str = "session.jsonl", data: bytes = PAYLOAD) -> Path:
    path = root / name
    path.write_bytes(data)
    return path


def dump_db(path: str | Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return "\n".join(conn.iterdump())
    finally:
        conn.close()


def rows(db_path: str | Path) -> list[tuple[str, ...]]:
    conn = sqlite3.connect(db_path)
    try:
        return [tuple(row) for row in conn.execute("SELECT * FROM sessions_meta")]
    finally:
        conn.close()


class CountingDecompressor:
    def __init__(self, payload: bytes = PAYLOAD) -> None:
        self.calls = 0
        self._payload = payload

    def __call__(self, raw: BinaryIO) -> BinaryIO:
        self.calls += 1
        raw.read()
        return io.BytesIO(self._payload)


class BlockingDecompressor:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, raw: BinaryIO) -> BinaryIO:
        raw.read()
        self.entered.set()
        if not self.release.wait(timeout=2.0):
            raise TimeoutError("test decompressor was not released")
        return io.BytesIO(PAYLOAD)


def test_threat01_symlink_escape_is_rejected(tmp_path: Path) -> None:
    """THREAT-01: внешний файл не читается и не попадает в SQLite."""
    cfg = make_cfg(tmp_path)
    outside = write_session(tmp_path, "outside.jsonl", CANARY_OUTSIDE.encode())
    (Path(cfg.sessions_dir) / "escape.jsonl").symlink_to(outside)
    store = SessionIndexStore(cfg)
    try:
        summary = store.scan_once()
        assert summary.symlink_rejected >= 1
        assert summary.indexed_sessions == 0
        assert CANARY_OUTSIDE not in dump_db(store.db_path)
        assert rows(store.db_path) == []
    finally:
        store.close()


def test_clm05_sqlite_contains_only_aggregate_metadata(tmp_path: Path) -> None:
    """CLM-05: дамп БД не содержит промптов, API-ключей и текста диалога."""
    cfg = make_cfg(tmp_path)
    write_session(Path(cfg.sessions_dir))
    store = SessionIndexStore(cfg)
    try:
        store.scan_once()
        dump = dump_db(store.db_path)
        assert CANARY_PROMPT not in dump
        assert CANARY_SECRET not in dump
        assert "message" not in dump
        assert "apiKey" not in dump
        assert rows(store.db_path)[0][1:3] == ("session-1", len(PAYLOAD))
    finally:
        store.close()


def test_zstd_extension_is_indexed_and_decompressed(tmp_path: Path) -> None:
    """W08H: .jsonl.zstd индексируется, сжимается и извлекает session_id."""
    cfg = make_cfg(tmp_path)
    payload = b'{"ts_epoch": 200.0}\n'
    write_session(Path(cfg.sessions_dir), "fallback-id.jsonl.zstd", payload)
    decompressor = CountingDecompressor(payload)
    store = SessionIndexStore(cfg, decompressor=decompressor)
    try:
        summary = store.scan_once()
        row = rows(store.db_path)[0]
        assert summary.indexed_sessions == 1
        assert decompressor.calls == 1
        assert row[0] == "fallback-id.jsonl.zstd"
        assert row[1] == "fallback-id"
        assert row[4:6] == (1, 0)
        assert summary.error_count == 0
    finally:
        store.close()


def test_incremental_scan_skips_unchanged_without_decompression(tmp_path: Path) -> None:
    """Инкрементальный пропуск: второй scan не вызывает декомпрессор."""
    cfg = make_cfg(tmp_path)
    write_session(Path(cfg.sessions_dir), "session.jsonl.zst", b"compressed-placeholder")
    decompressor = CountingDecompressor()
    store = SessionIndexStore(cfg, decompressor=decompressor)
    try:
        store.scan_once()
        summary = store.scan_once()
        assert decompressor.calls == 1
        assert summary.skipped_unchanged == 1
        assert summary.indexed_sessions == 1
    finally:
        store.close()


def test_zstandard_binary_reader_uses_text_wrapper(tmp_path: Path) -> None:
    """The Python <3.14 fallback reads binary chunks without line iteration."""
    cfg = make_cfg(tmp_path)
    write_session(Path(cfg.sessions_dir), "session.jsonl.zstd", b"compressed")

    class BinaryReader(io.BytesIO):
        def __iter__(self) -> BinaryReader:
            raise io.UnsupportedOperation("binary reader has no line iterator")

        def readline(self, size: int = -1) -> bytes:
            raise io.UnsupportedOperation("binary reader has no readline")

    reader = BinaryReader(b'{"session_id":"binary","message":"\xff"}\n{"ts":200}\n')
    captured_raw: list[BinaryIO] = []

    def stream_reader(raw: BinaryIO, *, closefd: bool) -> BinaryReader:
        assert closefd is False
        captured_raw.append(raw)
        return reader

    module = SimpleNamespace(ZstdDecompressor=lambda: SimpleNamespace(stream_reader=stream_reader))

    def import_module(name: str) -> SimpleNamespace:
        if name == "compression.zstd":
            raise ImportError(name)
        assert name == "zstandard"
        return module

    store = SessionIndexStore(cfg)
    try:
        with patch("core.session_index.importlib.import_module", side_effect=import_module):
            summary = store.scan_once()
        assert summary.error_count == 0
        assert summary.indexed_sessions == 1
        assert rows(store.db_path)[0][1] == "binary"
        assert rows(store.db_path)[0][4:6] == (2, 0)
        assert reader.closed
        assert captured_raw[0].closed
    finally:
        store.close()


def test_scanned_files_counts_all_eligible_visits(tmp_path: Path) -> None:
    """Both initial indexing and unchanged visits contribute to scan counters."""
    cfg = make_cfg(tmp_path)
    root = Path(cfg.sessions_dir)
    write_session(root, "one.jsonl")
    write_session(root, "two.jsonl")
    write_session(root, "ignored.txt")
    (root / "directory.jsonl").mkdir()
    store = SessionIndexStore(cfg)
    try:
        first = store.scan_once()
        assert first.scanned_files == 2
        assert first.indexed_sessions == 2
        second = store.scan_once()
        assert second.scanned_files == 4
        assert second.skipped_unchanged == 2
    finally:
        store.close()


@pytest.mark.parametrize("suffix", ["zst", "zstd"])
def test_cli_zstd_failure_preserves_prior_aggregate(tmp_path: Path, suffix: str) -> None:
    """A valid stdout prefix followed by a failed exit never replaces metadata."""
    cfg = make_cfg(tmp_path)
    path = write_session(Path(cfg.sessions_dir), f"session.jsonl.{suffix}", b"valid")
    store = SessionIndexStore(cfg, decompressor=CountingDecompressor(b'{"session_id":"prior"}\n'))
    try:
        store.scan_once()
        prior = rows(store.db_path)
        store._decompressor = None
        path.write_bytes(b"corrupt-truncated-frame")
        process = SimpleNamespace(
            stdout=io.BytesIO(b'{"session_id":"partial"}\n'), returncode=None,
        )

        def wait(timeout: float) -> int:
            assert timeout > 0
            assert process.stdout.tell() == len(process.stdout.getvalue())
            assert not process.stdout.closed
            process.returncode = 1
            return 1

        with patch("core.session_index.subprocess.Popen") as popen, patch(
            "core.session_index.importlib.import_module", side_effect=ImportError
        ):
            popen.return_value = process
            with patch.object(process, "wait", side_effect=wait, create=True), patch.object(
                process, "poll", return_value=1, create=True
            ), patch.object(process, "kill", create=True) as kill:
                summary = store.scan_once()
                assert summary.error_count == 1
                assert rows(store.db_path) == prior
                assert process.stdout.closed
                kill.assert_not_called()
    finally:
        store.close()


def test_prune_missing_cleans_rotated_and_deleted_files(tmp_path: Path) -> None:
    """Ротация и удаление файла автоматически удаляют старую строку."""
    cfg = make_cfg(tmp_path)
    original = write_session(Path(cfg.sessions_dir), "old.jsonl")
    store = SessionIndexStore(cfg)
    try:
        store.scan_once()
        rotated = original.rename(original.with_name("new.jsonl"))
        store.scan_once()
        assert [row[0] for row in rows(store.db_path)] == ["new.jsonl"]
        rotated.unlink()
        summary = store.scan_once()
        assert rows(store.db_path) == []
        assert summary.indexed_sessions == 0
    finally:
        store.close()


def test_permissions_and_summary_do_not_wait_for_slow_scan(tmp_path: Path) -> None:
    """Права 0o600 и get_summary не блокируется медленным декомпрессором."""
    cfg = make_cfg(tmp_path)
    write_session(Path(cfg.sessions_dir), "session.jsonl.zst", b"compressed-placeholder")
    decompressor = BlockingDecompressor()
    worker = SessionIndexWorker(cfg, lambda summary: None, decompressor=decompressor)
    try:
        assert decompressor.entered.wait(timeout=1.0)
        assert stat.S_IMODE(Path(worker._store.db_path).stat().st_mode) == 0o600
        started = time.perf_counter()
        for _ in range(20):
            assert worker.get_summary().enabled is True
        elapsed_ms = (time.perf_counter() - started) * 1000
        assert elapsed_ms < 50.0
    finally:
        decompressor.release.set()
        assert worker.quiesce(timeout_s=1.0) is True
        worker.close(timeout_s=1.0)


def test_disabled_worker_has_no_background_thread(tmp_path: Path) -> None:
    """Флаг session_index_enabled=False запрещает фоновое сканирование."""
    cfg = make_cfg(tmp_path, enabled=False)
    worker = SessionIndexWorker(cfg, lambda summary: None)
    try:
        assert worker.get_summary().enabled is False
        assert worker.quiesce(timeout_s=0.01) is True
    finally:
        worker.close(timeout_s=0.01)
