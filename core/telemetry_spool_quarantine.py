"""Изоляция poison-строк, retry+min-age гейт и ограниченный 0o600-карантин для NDJSON-спула."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from core.telemetry_spool_common import SpoolRow, WriteFn, write_600

QUARANTINE_NAME = "quarantine.poison.ndjson"
DEFAULT_QUARANTINE_MAX_BYTES = 1 << 20
_MIN_STUB_BYTES = 128
HolKey = tuple[str, int, int]
HealthFn = Callable[[], bool]


@dataclass(frozen=True)
class IsolationResult:
    """Итог построчной изоляции: сохранённые, poison, записанные в карантин и системный сбой БД."""

    saved: int
    poison: int
    quarantined: int
    systemic_outage: bool = False


class PoisonRetryGate:
    """Гейт детекции HOL-poison: срабатывает только при attempts >= max_retries И elapsed >= min_age_s."""

    def __init__(self) -> None:
        self._state: dict[HolKey, tuple[int, float]] = {}

    def clear(self) -> None:
        self._state.clear()

    def record_failure(
        self, key: HolKey, now: float, max_retries: int, min_age_s: float
    ) -> bool:
        """Зафиксировать сбой HOL-батча; не сбрасывает состояние до подтверждённого разрешения батча."""
        prev_n, first_ts = self._state.get(key, (0, now))
        attempts = prev_n + 1
        elapsed = max(0.0, now - first_ts)
        self._state = {key: (attempts, first_ts)}
        return attempts >= max(1, max_retries) and elapsed >= max(0.0, min_age_s)


def _dump_ascii(obj: object) -> bytes:
    """Сериализовать объект в чистый ASCII NDJSON (lone surrogates -> \\uXXXX без UnicodeEncodeError)."""
    return (
        json.dumps(obj, ensure_ascii=True, separators=(",", ":"), default=str).encode(
            "ascii"
        )
        + b"\n"
    )


def _truncation_stub(raw: bytes, max_bytes: int) -> bytes:
    """Построить валидную JSON-заглушку усечения размером <= `max_bytes` без байтового среза JSON."""
    orig_bytes = len(raw)
    empty = _dump_ascii(
        {"_quarantine_truncated": True, "orig_bytes": orig_bytes, "preview": ""}
    )
    if len(empty) <= max_bytes:
        text = raw.rstrip(b"\n").decode("ascii", errors="replace")
        lo, hi, best = 0, min(len(text), max_bytes - len(empty)), empty
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = _dump_ascii(
                {
                    "_quarantine_truncated": True,
                    "orig_bytes": orig_bytes,
                    "preview": text[:mid],
                }
            )
            if len(cand) <= max_bytes:
                best, lo = cand, mid + 1
            else:
                hi = mid - 1
        return best
    minimal = _dump_ascii({"_quarantine_truncated": True, "orig_bytes": orig_bytes})
    if len(minimal) <= max_bytes:
        return minimal
    tiny = b'{"_qt":1}\n'
    return tiny if len(tiny) <= max_bytes else b""


def _encode_quarantine_line(row: SpoolRow, max_bytes: int) -> bytes:
    """Закодировать poison-строку в валидный ASCII NDJSON размером <= `max_bytes` байт."""
    raw = _dump_ascii(row)
    return raw if len(raw) <= max_bytes else _truncation_stub(raw, max_bytes)


def _fit_tail_lines(lines: Sequence[bytes], max_bytes: int) -> tuple[bytes, int]:
    """Выбрать суффикс полных NDJSON-строк суммарным размером <= `max_bytes` и их точное число."""
    kept: list[bytes] = []
    used = 0
    for line in reversed(lines):
        if not line or used + len(line) > max_bytes:
            break
        kept.append(line)
        used += len(line)
    kept.reverse()
    return b"".join(kept), len(kept)


def _prepare_spool_dir(spool_dir: str) -> None:
    created = not os.path.isdir(spool_dir)
    os.makedirs(spool_dir, mode=0o700, exist_ok=True)
    if created:
        os.chmod(spool_dir, 0o700)


def _file_size_or_zero(path: str) -> int:
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


def write_quarantine_rows(
    spool_dir: str,
    rows: Sequence[SpoolRow],
    max_bytes: int = DEFAULT_QUARANTINE_MAX_BYTES,
) -> int:
    """Записать poison-строки в 0o600 `quarantine.poison.ndjson`; вернуть точное число сохранённых строк."""
    if not rows or max_bytes <= 0:
        return 0
    try:
        _prepare_spool_dir(spool_dir)
        per_row = max_bytes // len(rows)
        line_cap = (
            per_row if len(rows) > 1 and per_row >= _MIN_STUB_BYTES else max_bytes
        )
        lines = [_encode_quarantine_line(row, line_cap) for row in rows]
        payload, written = _fit_tail_lines(lines, max_bytes)
        if not payload or written <= 0:
            return 0
        path = os.path.join(spool_dir, QUARANTINE_NAME)
        write_600(
            path, payload, append=(_file_size_or_zero(path) + len(payload) <= max_bytes)
        )
        return written
    except (OSError, ValueError, TypeError):
        return 0


def _probe_healthy(is_db_healthy: HealthFn | None) -> bool:
    """Проверить здоровье БД fail-closed: сбой пробы трактуется как системная недоступность БД."""
    if is_db_healthy is None:
        return True
    try:
        return bool(is_db_healthy())
    except Exception:  # noqa: BLE001 - исключение health-пробы означает системный сбой БД
        return False


def _split_rows(
    events: Sequence[SpoolRow], invoke_write: WriteFn
) -> tuple[int, list[SpoolRow]]:
    """Построчно разделить батч на успешно сохранённые и сбойные (poison) строки."""
    saved = 0
    poison: list[SpoolRow] = []
    for row in events:
        res = invoke_write([row])
        if res is None:
            poison.append(row)
        else:
            saved += res
    return saved, poison


def isolate_poison_batch(
    events: Sequence[SpoolRow],
    invoke_write: WriteFn,
    spool_dir: str,
    max_bytes: int = DEFAULT_QUARANTINE_MAX_BYTES,
    *,
    is_db_healthy: HealthFn | None = None,
) -> IsolationResult:
    """Построчно изолировать poison-батч, отделяя системный сбой БД от дефекта отдельных строк."""
    if not events:
        return IsolationResult(0, 0, 0, False)
    if len(events) == 1:
        if not _probe_healthy(is_db_healthy):
            return IsolationResult(0, 0, 0, True)
        saved, poison = 0, list(events)
    else:
        saved, poison = _split_rows(events, invoke_write)
        if saved == 0 and poison:
            return IsolationResult(0, 0, 0, True)
    quarantined = write_quarantine_rows(spool_dir, poison, max_bytes) if poison else 0
    return IsolationResult(saved, len(poison), quarantined, False)
