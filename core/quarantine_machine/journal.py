"""Append-only журнал событий journal.jsonl под отдельным journal.lock (AD-009(5), CD-005)."""

from __future__ import annotations

import fcntl
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class JournalRecord:
    """Событие журнала единой схемы CD-005."""

    ts: float
    op: str
    key: str | None
    outcome: str
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)


def _write_locked_line(journal_path: Path, lock_path: Path, payload: bytes) -> None:
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        fd = os.open(str(journal_path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o644)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def append_journal(state_dir: Path, record: JournalRecord) -> None:
    """Пишет JSON-строку {ts, op, key, outcome, reason, details}; сбой идёт в stderr."""
    payload_obj = {
        "ts": record.ts,
        "op": record.op,
        "key": record.key,
        "outcome": record.outcome,
        "reason": record.reason,
        "details": record.details,
    }
    line = (json.dumps(payload_obj, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        _write_locked_line(state_dir / "journal.jsonl", state_dir / "journal.lock", line)
    except OSError as exc:
        print(f"journal write error: {exc}", file=sys.stderr)
