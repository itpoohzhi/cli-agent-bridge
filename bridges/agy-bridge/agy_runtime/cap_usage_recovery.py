"""Восстановление снапшота использования шагов из хвоста транскрипта (W4-2).

RW-001: граница строки при offset>0 определяется байтом ПЕРЕД offset (b"\\n" -> строка полная).
RW-002: строгий DTO PlannerResponseRecord без raw dict cast; _record_usage - тонкий фасад.
RW-003/006: SSOT-константы (server.py max_step_blob_bytes/SHA_CHUNK_BYTES) + адаптивное окно.
RW-004: байтовый предфильтр PLANNER_RESPONSE до decode/json.loads (без внешних зависимостей).
FU-001: RecoveredUsageSnapshot(frozen=True, slots=True) реализует StepUsageSnapshot без cast.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Mapping, MutableMapping
from typing import TypeGuard

from core.turn_usage_fsm import StepUsageSnapshot
from core.usage_wire import (
    CACHE_READ_KEYS,
    extract_cache_read_tokens,
    extract_cache_read_tokens_with_conflict,
)

_DEFAULT_CID_RE = re.compile(r"^[0-9a-f-]{8,64}$")
_StepUsage = tuple[int, int, int | None, int]

# SSOT: bridges/agy-bridge/server.py AGY_BRIDGE_MAX_STEP_BLOB_BYTES (max_step_blob_bytes=262144).
# Замер 233 725 строк transcript.jsonl: p50=1116 Б, p95=4724 Б, max=34541 Б -> запас 7.6x.
DEFAULT_TAIL_BYTES = 262144
# SSOT: bridges/agy-bridge/server.py SHA_CHUNK_BYTES (1 MiB системный буфер чтения).
READ_CHUNK_BYTES = 1048576
# 4 MiB потолок адаптивного окна: замер 233 739 строк transcript_full.jsonl: max=1 179 888 Б
# (запас 3.5x); не даёт расшириться до полного чтения больших транскриптов.
MAX_ADAPTIVE_TAIL_BYTES = 4 * READ_CHUNK_BYTES


@dataclass(frozen=True, slots=True)
class RecoveredUsageSnapshot:
    """FU-001: структурно реализует протокол StepUsageSnapshot (без cast)."""

    last_step_usage: _StepUsage | None = None
    turn_output_tokens_sum: int = 0
    observed_planner_steps: int = 0
    observed_planner_steps_saturated: bool = False
    completeness: bool = False
    invalid_records_count: int = 0


@dataclass(frozen=True, slots=True)
class PlannerResponseRecord:
    """RW-002: строгий DTO одной PLANNER_RESPONSE-строки; extra-поля игнорируются."""

    step_index: int
    input_tokens: int
    cache_read_tokens: int | None
    output_tokens: int

    def as_tuple(self) -> _StepUsage:
        return self.step_index, self.input_tokens, self.cache_read_tokens, self.output_tokens

    @classmethod
    def from_raw(cls, parsed: object) -> PlannerResponseRecord | None:
        """Принимает только Mapping (никакого raw dict cast); None при любом неверном поле."""
        if not isinstance(parsed, Mapping):
            return None
        if parsed.get("type") != "PLANNER_RESPONSE":
            return None
        idx = parsed.get("step_index")
        inp = parsed.get("input_tokens")
        out_tok = parsed.get("output_tokens")
        if not (_is_nonnegative_int(idx) and _is_nonnegative_int(inp) and _is_nonnegative_int(out_tok)):
            return None
        for k in CACHE_READ_KEYS:
            if k in parsed and parsed[k] is not None and not _is_nonnegative_int(parsed[k]):
                return None
        try:
            _, alias_conflict = extract_cache_read_tokens_with_conflict(parsed)
            if alias_conflict:
                return None
            cache = extract_cache_read_tokens(parsed)
        except (TypeError, ValueError, KeyError):
            return None
        if cache is not None and not _is_nonnegative_int(cache):
            return None
        return cls(step_index=idx, input_tokens=inp, cache_read_tokens=cache, output_tokens=out_tok)


def preserve_source_cid(
    out: MutableMapping[str, object],
    run: object,
    ctx: Mapping[str, object] | None = None,
    *,
    cid_re: re.Pattern[str] | None = None,
) -> str:
    pattern = cid_re or _DEFAULT_CID_RE
    current = out.get("conversation_id")
    tail = getattr(run, "_tail", None)
    candidates = (
        current,
        getattr(run, "run_cid", ""),
        getattr(tail, "cid", ""),
        (ctx or {}).get("conversation_id"),
    )
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate or pattern.fullmatch(candidate) is None:
            continue
        if current != candidate:
            out["conversation_id"] = candidate
        return candidate
    return ""


def _is_nonnegative_int(value: object) -> TypeGuard[int]:
    return type(value) is int and value >= 0


def _is_usage_snapshot(value: object) -> TypeGuard[StepUsageSnapshot]:
    return all(hasattr(value, k) for k in ("last_step_usage", "turn_output_tokens_sum", "observed_planner_steps", "completeness"))


def _read_tail_window(path: Path, max_tail_bytes: int) -> tuple[list[bytes], bool]:
    """RW-001: читает ровно max_tail_bytes байт с offset; возвращает (строки, had_more_prefix).

    При offset > 0 байт перед offset определяет границу строки: b"\\n" -> первая строка
    полная и НЕ отбрасывается; любой другой байт (в т.ч. b"\\r" или середина UTF-8) ->
    обрезанная первая строка отбрасывается. Никогда не читает дальше конца файла.
    """
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            return [], False
        size = file_stat.st_size
        offset = max(0, size - max_tail_bytes)
        starts_mid_line = False
        if offset > 0:
            _ = os.lseek(fd, offset - 1, os.SEEK_SET)
            starts_mid_line = os.read(fd, 1) != b"\n"
        _ = os.lseek(fd, offset, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = max_tail_bytes
        while remaining > 0:
            chunk = os.read(fd, min(remaining, READ_CHUNK_BYTES))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        lines = b"".join(chunks).splitlines()
        if offset > 0 and starts_mid_line and lines:
            lines = lines[1:]
        return lines, offset > 0
    except (OSError, ValueError, OverflowError):
        return [], False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_tail_lines(path: Path, max_tail_bytes: int) -> list[bytes]:
    """Обратная совместимость: только строки хвоста (без флага had_more_prefix)."""
    return _read_tail_window(path, max_tail_bytes)[0]


def _record_usage(rec: object) -> _StepUsage | None:
    """RW-002: тонкий фасад к PlannerResponseRecord.from_raw (для старых unit-тестов)."""
    parsed = PlannerResponseRecord.from_raw(rec)
    if parsed is None:
        return None
    return parsed.as_tuple()


def _best_planner_usage(lines: list[bytes], min_step_index: int = 0) -> _StepUsage | None:
    """RW-004: байтовый предфильтр до decode/json.loads; выбирает максимальный step_index."""
    best: _StepUsage | None = None
    for line in lines:
        if b'"PLANNER_RESPONSE"' not in line:
            continue
        try:
            parsed: object = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            continue
        usage = _record_usage(parsed)
        if usage is None or usage[0] < min_step_index:
            continue
        if best is None or usage[0] > best[0]:
            best = usage
    return best


def _adaptive_best_usage(path: Path, min_step_index: int = 0) -> _StepUsage | None:
    """RW-006: удваивает окно от DEFAULT_TAIL_BYTES до MAX_ADAPTIVE_TAIL_BYTES / начала файла."""
    window = DEFAULT_TAIL_BYTES
    while True:
        lines, had_more_prefix = _read_tail_window(path, window)
        usage = _best_planner_usage(lines, min_step_index)
        if usage is not None or not had_more_prefix or window >= MAX_ADAPTIVE_TAIL_BYTES:
            return usage
        window = min(MAX_ADAPTIVE_TAIL_BYTES, window * 2)


def _apply_usage(
    snap: StepUsageSnapshot,
    usage: _StepUsage,
    snapshot_factory: Callable[..., StepUsageSnapshot] | None,
) -> StepUsageSnapshot:
    """FU-001: строит снапшот типизированно (Callable[..., StepUsageSnapshot] - без cast)."""
    factory = snapshot_factory or RecoveredUsageSnapshot
    return factory(
        last_step_usage=usage,
        turn_output_tokens_sum=snap.turn_output_tokens_sum,
        observed_planner_steps=max(1, snap.observed_planner_steps),
        observed_planner_steps_saturated=snap.observed_planner_steps_saturated,
        completeness=snap.completeness,
        invalid_records_count=snap.invalid_records_count,
    )


def recover_step_usage_snapshot(
    cid: str,
    snap: StepUsageSnapshot,
    *,
    select_transcript_fn: Callable[[str], Path | None] | None = None,
    snapshot_factory: Callable[..., StepUsageSnapshot] | None = None,
    max_tail_bytes: int | None = None,
    min_step_index: int = 0,
) -> StepUsageSnapshot:
    """RW-003: явное окно читается ровно (без расширения); None -> адаптивное расширение."""
    if snap.last_step_usage is not None or not cid or select_transcript_fn is None:
        return snap
    if max_tail_bytes is not None and (type(max_tail_bytes) is not int or max_tail_bytes <= 0):
        return snap
    try:
        path = select_transcript_fn(cid)
    except (OSError, TypeError, ValueError):
        return snap
    if path is None:
        return snap
    if max_tail_bytes is not None:
        usage = _best_planner_usage(_read_tail_window(path, max_tail_bytes)[0], min_step_index)
    else:
        usage = _adaptive_best_usage(path, min_step_index)
    if usage is None:
        return snap
    return _apply_usage(snap, usage, snapshot_factory)


def prepare_step_usage_snapshot(
    out: MutableMapping[str, object],
    run: object,
    snap: object,
    deps: tuple[
        StepUsageSnapshot,
        re.Pattern[str],
        Callable[[str], Path | None],
        Callable[..., StepUsageSnapshot],
    ],
    min_step_index: int = 0,
) -> StepUsageSnapshot:
    empty_snap, cid_re, select_fn, snap_cls = deps
    cid = preserve_source_cid(out, run, cid_re=cid_re)
    base: StepUsageSnapshot = snap if _is_usage_snapshot(snap) else empty_snap
    if getattr(base, "last_step_usage", None) is not None:
        return base
    return recover_step_usage_snapshot(cid, base, select_transcript_fn=select_fn, snapshot_factory=snap_cls, min_step_index=min_step_index)
