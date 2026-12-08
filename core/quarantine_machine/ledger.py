"""Персистентность леджера v2: flock (LOCK_SH/LOCK_EX), атомарная запись и схема (AD-009)."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar, cast

from .aliases import merge_alias_record, migrate_alias_records
from .models import (
    VALID_STATES,
    LedgerDict,
    RecordDict,
    is_valid_ts,
    make_empty_ledger,
    parse_pair_key,
)

T = TypeVar("T")

_REQUIRED_RECORD_FIELDS: frozenset[str] = frozenset(
    {
        "key",
        "model",
        "transport",
        "state",
        "escalation_level",
        "quarantine_until",
        "amnesty_at",
        "probe_locked_until",
        "probe_attempted_at",
        "probe_count",
        "probe_extensions",
        "healthy_streak",
        "last_ok_at",
        "last_event_at",
        "grace_started_at",
        "landing_due_at",
        "fail_timestamps",
        "sparse_fail_timestamps",
        "legacy",
        "legacy_fails",
    }
)
_OPTIONAL_TS_FIELDS: tuple[str, ...] = (
    "quarantine_until",
    "amnesty_at",
    "probe_locked_until",
    "probe_attempted_at",
    "last_ok_at",
    "last_event_at",
    "grace_started_at",
    "landing_due_at",
)


class LedgerError(RuntimeError):
    """Ошибка чтения, блокировки, записи или целостности леджера (READ_ERROR)."""


def _is_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_ts_list(value: Any, name: str) -> None:
    if not isinstance(value, list):
        raise LedgerError(f"{name} must be a list")
    for item in value:
        if not is_valid_ts(item):
            raise LedgerError(f"{name} element must be valid timestamp")


def _validate_optional_fields(raw: dict[str, Any]) -> None:
    for field_name in _OPTIONAL_TS_FIELDS:
        val = raw[field_name]
        if val is not None and not is_valid_ts(val):
            raise LedgerError(f"invalid timestamp field: {field_name}")
    lf = raw["legacy_fails"]
    if lf is not None and not _is_nonneg_int(lf):
        raise LedgerError("invalid legacy_fails")


def _validate_record_identity(key: str, raw: dict[str, Any]) -> None:
    model, transport = parse_pair_key(key)
    missing = _REQUIRED_RECORD_FIELDS - set(raw.keys())
    if missing:
        raise LedgerError(f"record missing fields: {sorted(missing)}")
    if raw["key"] != key or raw["model"] != model or raw["transport"] != transport:
        raise LedgerError("record key/model/transport mismatch")


def _validate_record(key: Any, raw: Any) -> None:
    if not isinstance(key, str) or not isinstance(raw, dict):
        raise LedgerError("record key/value invalid")
    _validate_record_identity(key, raw)
    state = raw["state"]
    if (
        not isinstance(state, str)
        or state not in VALID_STATES
        or not isinstance(raw["legacy"], bool)
    ):
        raise LedgerError("invalid state or legacy flag")
    for int_field in ("escalation_level", "probe_count", "probe_extensions", "healthy_streak"):
        if not _is_nonneg_int(raw[int_field]):
            raise LedgerError(f"invalid int field: {int_field}")
    _validate_optional_fields(raw)
    _validate_ts_list(raw["fail_timestamps"], "fail_timestamps")
    _validate_ts_list(raw["sparse_fail_timestamps"], "sparse_fail_timestamps")


def _validate_meta(meta: dict[str, Any]) -> None:
    last_tick = meta.get("last_tick_at")
    if last_tick is not None and not is_valid_ts(last_tick):
        raise LedgerError("invalid meta.last_tick_at")
    count = meta.get("hard_exclude_count", 0)
    if not _is_nonneg_int(count):
        raise LedgerError("invalid meta.hard_exclude_count")
    digest = meta.get("hard_exclude_digest")
    if digest is not None and not isinstance(digest, str):
        raise LedgerError("invalid meta.hard_exclude_digest")


def validate_ledger_data(raw: Any) -> LedgerDict:
    """Строго валидирует верхний уровень, meta и все записи леджера v2."""
    if not isinstance(raw, dict):
        raise LedgerError("ledger root must be an object")
    if raw.get("schema_version") != 2 or isinstance(raw.get("schema_version"), bool):
        raise LedgerError("unsupported schema_version")
    meta = raw.get("meta")
    records = raw.get("records")
    if not isinstance(meta, dict) or not isinstance(records, dict):
        raise LedgerError("meta and records must be objects")
    _validate_meta(meta)
    for k, rec in records.items():
        try:
            _validate_record(k, rec)
        except ValueError as exc:
            raise LedgerError(str(exc)) from exc
    return cast(LedgerDict, cast(object, raw))


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _atomic_write_json(path: Path, data: LedgerDict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".ledger-v2-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        _fsync_dir(path.parent)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _release_lock(lock_fd: int) -> None:
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


class Ledger:
    """Атомарный файловый леджер v2 под POSIX flock с fail-closed ОSError -> LedgerError."""

    def __init__(self, state_dir: Path, ledger_path: Path | None = None) -> None:
        self.state_dir = Path(state_dir)
        self.path = (
            Path(ledger_path) if ledger_path is not None else self.state_dir / "ledger-v2.json"
        )
        self.lock_path = self.path.with_suffix(".lock")

    def _read_unlocked(self) -> LedgerDict:
        if not self.path.exists():
            return make_empty_ledger()
        try:
            text = self.path.read_text(encoding="utf-8")
            raw = json.loads(text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LedgerError(f"cannot read ledger: {exc}") from exc
        return validate_ledger_data(raw)

    def _run_locked(self, lock_mode: int, action: Callable[[], T]) -> T:
        lock_fd: int | None = None
        result_ready = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o644)
            fcntl.flock(lock_fd, lock_mode)
            result = action()
            result_ready = True
            return result
        except OSError as exc:
            raise LedgerError(f"ledger lock/io error: {exc}") from exc
        finally:
            if lock_fd is not None:
                try:
                    _release_lock(lock_fd)
                except OSError as exc:
                    if result_ready:
                        raise LedgerError(f"ledger unlock error: {exc}") from exc

    def read_snapshot(self) -> LedgerDict:
        """Читает снимок леджера под LOCK_SH (без мутации)."""
        try:
            if not self.path.exists() and not self.lock_path.exists():
                return make_empty_ledger()
        except OSError as exc:
            raise LedgerError(f"cannot stat ledger: {exc}") from exc
        return self._run_locked(fcntl.LOCK_SH, self._read_unlocked)

    def peek_record(self, key: str, *, read_only: bool = False) -> tuple[LedgerDict, RecordDict | None]:
        """Читает запись; read_only использует атомарный снимок без создания lock-файла."""
        snap = self._read_unlocked() if read_only else self.read_snapshot()
        rec = snap["records"].get(key)
        alias = snap["records"].get(f"{key}-bridge-http")
        return snap, merge_alias_record(key, rec, alias) if alias is not None else rec

    def migrate_alias_records(self) -> None:
        """Migrate at startup only if aliases exist; recheck under the write lock."""
        snap = self._read_unlocked()  # Atomic file snapshot; no lock-file creation on the fast path.
        if any(key.split("|", 1)[1].endswith("-bridge-http") for key in snap["records"]):
            self.transact(lambda _data: (False, None))

    def transact(self, mutator: Callable[[LedgerDict], tuple[bool, T]]) -> T:
        """Read-modify-write под LOCK_EX; пишет только при изменении или миграции alias."""

        def _body() -> T:
            data = self._read_unlocked()
            migrated = migrate_alias_records(data)
            changed, result = mutator(data)
            if changed or migrated:
                _atomic_write_json(self.path, data)
            return result

        return self._run_locked(fcntl.LOCK_EX, _body)
