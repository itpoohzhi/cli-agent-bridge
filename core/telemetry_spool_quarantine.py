"""Изоляция poison-строк, retry+min-age гейт и ограниченный 0o600-карантин для NDJSON-спула."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence

from core.telemetry_spool_common import SpoolRow, WriteFn, write_600

QUARANTINE_NAME = "quarantine.poison.ndjson"
DEFAULT_QUARANTINE_MAX_BYTES = 1 << 20
HolKey = tuple[str, int, int]


class PoisonRetryGate:
    """Гейт детекции HOL-poison: срабатывает только при attempts >= max_retries И elapsed >= min_age_s."""

    def __init__(self) -> None:
        self._state: dict[HolKey, tuple[int, float]] = {}

    def clear(self) -> None:
        self._state.clear()

    def record_failure(
        self, key: HolKey, now: float, max_retries: int, min_age_s: float
    ) -> bool:
        """Зафиксировать сбой HOL-батча; вернуть True, когда оба порога (число и возраст) выполнены."""
        prev_n, first_ts = self._state.get(key, (0, now))
        attempts = prev_n + 1
        elapsed = max(0.0, now - first_ts)
        if attempts < max(1, max_retries) or elapsed < max(0.0, min_age_s):
            self._state = {key: (attempts, first_ts)}
            return False
        self._state.clear()
        return True


def _encode_quarantine_line(row: SpoolRow, max_bytes: int) -> bytes:
    """Закодировать poison-строку в NDJSON не длиннее `max_bytes` байт."""
    raw = (
        json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
        + b"\n"
    )
    if len(raw) <= max_bytes:
        return raw
    budget = max(0, max_bytes - 64)
    preview = raw[:budget].decode("utf-8", errors="ignore")
    stub = (
        json.dumps(
            {"_quarantine_truncated": True, "preview": preview},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    if len(stub) <= max_bytes:
        return stub
    return stub[: max(0, max_bytes - 1)] + b"\n"


def _fit_tail_lines(lines: Sequence[bytes], max_bytes: int) -> bytes:
    """Выбрать суффикс полных NDJSON-строк суммарным размером <= `max_bytes`."""
    kept: list[bytes] = []
    used = 0
    for line in reversed(lines):
        if used + len(line) > max_bytes:
            break
        kept.append(line)
        used += len(line)
    kept.reverse()
    return b"".join(kept)


def write_quarantine_rows(
    spool_dir: str,
    rows: Sequence[SpoolRow],
    max_bytes: int = DEFAULT_QUARANTINE_MAX_BYTES,
) -> int:
    """Записать poison-строки в ограниченный 0o600 `quarantine.poison.ndjson`; ошибки I/O не роняют ингест."""
    if not rows or max_bytes <= 0:
        return 0
    try:
        created = not os.path.isdir(spool_dir)
        os.makedirs(spool_dir, mode=0o700, exist_ok=True)
        if created:
            os.chmod(spool_dir, 0o700)
        lines = [_encode_quarantine_line(row, max_bytes) for row in rows]
        payload = _fit_tail_lines(lines, max_bytes)
        if not payload:
            return 0
        path = os.path.join(spool_dir, QUARANTINE_NAME)
        try:
            cur_size = os.stat(path).st_size
        except OSError:
            cur_size = 0
        append = cur_size + len(payload) <= max_bytes
        write_600(path, payload, append=append)
        return len(rows)
    except OSError:
        return 0


def isolate_poison_batch(
    events: Sequence[SpoolRow],
    invoke_write: WriteFn,
    spool_dir: str,
    max_bytes: int = DEFAULT_QUARANTINE_MAX_BYTES,
) -> tuple[int, int]:
    """Построчно изолировать poison-батч: валидные строки записать в БД, сбойные — в карантин."""
    if not events:
        return 0, 0
    if len(events) == 1:
        poison = list(events)
        saved = 0
    else:
        saved = 0
        poison = []
        for row in events:
            res = invoke_write([row])
            if res is None:
                poison.append(row)
            else:
                saved += res
    if poison:
        write_quarantine_rows(spool_dir, poison, max_bytes)
    return saved, len(poison)
