from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import cast

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge")
)

from runtime_state import fd_walk, filesystem  # noqa: E402
from runtime_state.contracts import (  # noqa: E402
    RuntimeStateConfig,
    RuntimeStateIdentity,
    RuntimeStateLayout,
)
from runtime_state.layout import build_runtime_state_layout  # noqa: E402


_SUBPROCESS_READER = """
import json
import os
import sqlite3
import stat
import sys
from contextlib import closing

fd = int(sys.argv[1])
try:
    metadata = os.fstat(fd)
    assert stat.S_ISREG(metadata.st_mode)
    assert metadata.st_uid == os.geteuid()
    assert metadata.st_nlink == 1
    assert not metadata.st_mode & 0o022
    uri = f"file:/dev/fd/{fd}?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        row = connection.execute(
            "SELECT cid, turns FROM conversations WHERE cid = ?",
            ("cid-wal-1",),
        ).fetchone()
        print(json.dumps(row))
finally:
    os.close(fd)
"""


@pytest.fixture(autouse=True)
def _trust_fixture_ancestors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Allow fixture ancestors such as /tmp; verify every tested directory."""
    original = fd_walk.verify_directory
    ancestors = {
        parent: fd_walk.DirStamp(metadata.st_dev, metadata.st_ino)
        for parent in tmp_path.parents
        for metadata in (parent.stat(),)
    }

    def verify(fd: int, path: Path) -> fd_walk.DirStamp:
        expected = ancestors.get(path)
        if expected is None:
            return original(fd, path)
        metadata = os.fstat(fd)
        actual = fd_walk.DirStamp(metadata.st_dev, metadata.st_ino)
        if actual != expected:
            raise PermissionError("Fixture ancestor identity changed")
        return actual

    monkeypatch.setattr(fd_walk, "verify_directory", verify)
    monkeypatch.setattr(filesystem, "verify_directory", verify)


def _layout(tmp_path: Path, *, enabled: bool = True) -> RuntimeStateLayout:
    config = RuntimeStateConfig(
        enabled=enabled,
        root=tmp_path / "runtime-state",
    )
    identity = RuntimeStateIdentity(
        slot_name="synthetic-slot",
        generation="synthetic-generation",
        config_digest=config.config_digest,
    )
    layout = build_runtime_state_layout(
        config, identity, Path("/home/synthetic")
    )
    for _, directory in layout.reader_dirs:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return layout


@contextmanager
def _verified_database(
    database: Path, *, active_wal: bool = False
) -> Iterator[int]:
    with fd_walk.open_verified_dir(database.parent) as verified:
        with ExitStack() as stack:
            descriptors: list[int] = []
            suffixes = ("", "-wal", "-shm") if active_wal else ("",)
            for suffix in suffixes:
                fd = os.open(
                    database.name + suffix,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=verified.dir_fd,
                )
                stack.callback(os.close, fd)
                metadata = os.fstat(fd)
                assert stat.S_ISREG(metadata.st_mode)
                assert metadata.st_uid == os.geteuid()
                assert metadata.st_nlink == 1
                assert not metadata.st_mode & 0o022
                if active_wal:
                    assert metadata.st_size > 0
                descriptors.append(fd)
            yield descriptors[0]


def _read_conversation(
    path: Path, *, active_wal: bool = False
) -> tuple[str, int]:
    with _verified_database(path, active_wal=active_wal) as fd:
        uri = (
            f"{path.as_uri()}?mode=ro"
            if active_wal
            else f"file:/dev/fd/{fd}?mode=ro&immutable=1"
        )
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.execute("PRAGMA query_only=ON")
            row = cast(
                tuple[str, int] | None,
                connection.execute(
                    "SELECT cid, turns FROM conversations WHERE cid = ?",
                    ("cid-wal-1",),
                ).fetchone(),
            )
            assert row is not None
            return row


def _initialize_writer(writer: sqlite3.Connection) -> None:
    mode = cast(
        tuple[str],
        writer.execute("PRAGMA journal_mode=WAL").fetchone(),
    )
    assert mode[0].lower() == "wal"
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute(
        "CREATE TABLE conversations "
        "(cid TEXT PRIMARY KEY NOT NULL, turns INTEGER NOT NULL)"
    )
    writer.execute(
        "INSERT INTO conversations (cid, turns) VALUES (?, ?)",
        ("cid-wal-1", 1),
    )
    writer.commit()


def _read_in_subprocess(database: Path) -> object:
    with _verified_database(database) as fd:
        completed = subprocess.run(
            [sys.executable, "-c", _SUBPROCESS_READER, str(fd)],
            pass_fds=(fd,),
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    return cast(object, json.loads(completed.stdout))


def test_sqlite_wal_fd_ro_reads_same_cid_across_turns_and_subprocess(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    readers = dict(layout.reader_dirs)
    assert set(readers) == {"conversations", "brain", "implicit"}
    database = readers["conversations"] / "state.vscdb"

    with closing(sqlite3.connect(database)) as writer:
        _initialize_writer(writer)
        assert _read_conversation(database, active_wal=True) == ("cid-wal-1", 1)

        writer.execute(
            "UPDATE conversations SET turns = ? WHERE cid = ?",
            (2, "cid-wal-1"),
        )
        writer.commit()
        assert _read_conversation(database, active_wal=True) == ("cid-wal-1", 2)

        checkpoint = cast(
            tuple[int, int, int],
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(),
        )
        assert checkpoint == (0, 0, 0)
        assert _read_conversation(database) == ("cid-wal-1", 2)

    assert _read_conversation(database) == ("cid-wal-1", 2)
    assert _read_in_subprocess(database) == ["cid-wal-1", 2]


def _write_brain_database(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "CREATE TABLE synthetic_brain "
            "(id INTEGER PRIMARY KEY, content TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO synthetic_brain (content) VALUES (?)",
            ("synthetic memory",),
        )
        connection.commit()


def test_brain_anchor_positive_and_poisoned_db_rejected(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    readers = dict(layout.reader_dirs)
    brain = readers["brain"]
    brain_database = brain / "synthetic-brain.sqlite"
    _write_brain_database(brain_database)

    assert brain.is_dir()
    assert brain_database.is_file()
    assert brain_database.stat().st_size > 0
    assert sum(path.stat().st_size for path in brain.iterdir() if path.is_file()) > 0

    poisoned = readers["conversations"] / "state.vscdb"
    poisoned.write_bytes(b"synthetic corrupt SQLite database\n" * 32)
    with pytest.raises(sqlite3.DatabaseError):
        _read_conversation(poisoned)

    disabled = _layout(tmp_path, enabled=False)
    assert disabled.reader_dirs == ()
    assert disabled.mount_specs == ()
