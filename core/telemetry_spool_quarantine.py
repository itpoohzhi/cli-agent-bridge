"""Изоляция poison-строк, retry+min-age гейт и ограниченный 0o600-карантин для NDJSON-спула."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

from core.telemetry_spool_common import SpoolRow, WriteFn, write_600

QUARANTINE_NAME = "quarantine.poison.ndjson"
DEFAULT_QUARANTINE_MAX_BYTES = 1 << 20
_MIN_STUB_BYTES = 128
HolKey = tuple[str, int, int]
HealthFn = Callable[[], bool]


@dataclass(frozen=True)
class QuarantineTarget:
    """Назначение ограниченного 0o600-карантина poison-строк."""

    spool_dir: str
    max_bytes: int = DEFAULT_QUARANTINE_MAX_BYTES


@dataclass(frozen=True)
class IsolationResult:
    """Итог построчной изоляции: сохранённые, poison, карантин, системный сбой БД и сохранённые индексы."""

    saved: int
    poison: int
    quarantined: int
    systemic_outage: bool = False
    saved_indices: frozenset[int] = frozenset()


class PoisonRetryGate:
    """Гейт детекции HOL-poison: срабатывает только при attempts >= max_retries И elapsed >= min_age_s."""

    def __init__(self) -> None:
        self._state: dict[HolKey, tuple[int, float]] = {}
        self._saved: dict[HolKey, set[int]] = {}

    def clear(self) -> None:
        self._state.clear()
        self._saved.clear()

    def saved_indices(self, key: HolKey) -> frozenset[int]:
        """Индексы строк текущего HOL-батча, уже сохранённые в БД на предыдущих попытках."""
        return frozenset(self._saved.get(key, ()))

    def mark_saved(self, key: HolKey, indices: Iterable[int]) -> None:
        """Зафиксировать индексы сохранённых строк (ограничено единственным активным HOL-ключом)."""
        items = set(indices)
        if not items:
            return
        existing = self._saved.get(key)
        if existing is None:
            self._saved = {key: items}
        else:
            existing.update(items)

    def record_failure(
        self, key: HolKey, now: float, max_retries: int, min_age_s: float
    ) -> bool:
        """Зафиксировать сбой HOL-батча; при смене HOL-ключа сбрасывает saved_indices, иначе держит до clear()."""
        if self._saved and key not in self._saved:
            self._saved.clear()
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


def filter_unsaved_rows(
    events: Sequence[SpoolRow], saved_indices: AbstractSet[int]
) -> list[SpoolRow]:
    """Вернуть только ещё не сохранённые строки батча с сохранением исходного порядка."""
    if not saved_indices:
        return list(events)
    return [row for idx, row in enumerate(events) if idx not in saved_indices]


def _split_rows(
    events: Sequence[SpoolRow],
    invoke_write: WriteFn,
    already_saved: AbstractSet[int] = frozenset(),
) -> tuple[int, list[SpoolRow], set[int]]:
    """Построчно разделить батч, пропуская уже сохранённые индексы, на сохранённые и сбойные строки."""
    saved = 0
    failed: list[SpoolRow] = []
    newly_saved: set[int] = set()
    for idx, row in enumerate(events):
        if idx in already_saved:
            continue
        res = invoke_write([row])
        if res is None or res <= 0:
            failed.append(row)
        else:
            saved += res
            newly_saved.add(idx)
    return saved, failed, newly_saved


def _is_systemic_outage(
    *, is_db_healthy: HealthFn | None, batch_len: int, total_saved: int
) -> bool:
    """Единое правило outage vs poison: при наличии health-пробы решение всегда принимает _probe_healthy."""
    if is_db_healthy is not None:
        return not _probe_healthy(is_db_healthy)
    return batch_len > 1 and total_saved == 0


def _resolve_target(target: QuarantineTarget | str) -> tuple[str, int]:
    if isinstance(target, QuarantineTarget):
        return target.spool_dir, target.max_bytes
    return target, DEFAULT_QUARANTINE_MAX_BYTES


def isolate_poison_batch(
    events: Sequence[SpoolRow],
    invoke_write: WriteFn,
    target: QuarantineTarget | str,
    *,
    is_db_healthy: HealthFn | None = None,
    saved_indices: set[int] | None = None,
) -> IsolationResult:
    """Построчно изолировать poison-батч, отделяя системный сбой БД от дефекта отдельных строк."""
    if not events:
        return IsolationResult(0, 0, 0, False)
    prior = set(saved_indices) if saved_indices is not None else set()
    if len(events) == 1 and 0 not in prior:
        saved, failed, newly_saved = 0, list(events), set()
    else:
        saved, failed, newly_saved = _split_rows(events, invoke_write, prior)
    if saved_indices is not None and newly_saved:
        saved_indices.update(newly_saved)
    saved_set = frozenset(newly_saved)
    if not failed:
        return IsolationResult(saved, 0, 0, False, saved_set)
    if _is_systemic_outage(
        is_db_healthy=is_db_healthy,
        batch_len=len(events),
        total_saved=len(prior) + len(newly_saved),
    ):
        return IsolationResult(saved, 0, 0, True, saved_set)
    spool_dir, max_bytes = _resolve_target(target)
    quarantined = write_quarantine_rows(spool_dir, failed, max_bytes)
    return IsolationResult(saved, len(failed), quarantined, False, saved_set)
