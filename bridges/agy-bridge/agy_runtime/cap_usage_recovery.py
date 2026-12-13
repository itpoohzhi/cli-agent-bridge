from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Mapping, MutableMapping
from typing import TypeGuard, cast

from core.turn_usage_fsm import StepUsageSnapshot
from core.usage_wire import extract_cache_read_tokens

_DEFAULT_CID_RE = re.compile(r"^[0-9a-f-]{8,64}$")
_StepUsage = tuple[int, int, int | None, int]


@dataclass(frozen=True)
class RecoveredUsageSnapshot:
    last_step_usage: _StepUsage | None = None
    turn_output_tokens_sum: int = 0
    observed_planner_steps: int = 0
    observed_planner_steps_saturated: bool = False
    completeness: bool = False
    invalid_records_count: int = 0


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


def _read_tail_lines(path: Path, max_tail_bytes: int) -> list[bytes]:
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            return []
        offset = max(0, file_stat.st_size - max_tail_bytes)
        _ = os.lseek(fd, offset, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = max_tail_bytes
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 1048576))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        lines = b"".join(chunks).splitlines()
        if offset > 0 and lines:
            lines = lines[1:]
        return lines
    except (OSError, ValueError, OverflowError):
        return []
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _record_usage(rec: object) -> _StepUsage | None:
    if not isinstance(rec, dict):
        return None
    rec = cast("dict[str, object]", rec)
    if rec.get("type") != "PLANNER_RESPONSE":
        return None
    idx = rec.get("step_index")
    inp = rec.get("input_tokens")
    out_tok = rec.get("output_tokens")
    if not (_is_nonnegative_int(idx) and _is_nonnegative_int(inp) and _is_nonnegative_int(out_tok)):
        return None
    try:
        cache = extract_cache_read_tokens(rec)
    except (TypeError, ValueError, KeyError):
        return None
    if cache is not None and not _is_nonnegative_int(cache):
        return None
    return idx, inp, cache, out_tok


def _best_planner_usage(lines: list[bytes]) -> _StepUsage | None:
    best: _StepUsage | None = None
    for line in lines:
        try:
            parsed: object = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(parsed, dict):
            continue
        rec = cast("dict[str, object]", parsed)
        usage = _record_usage(rec)
        if usage is None:
            continue
        if best is None or usage[0] > best[0]:
            best = usage
    return best


def recover_step_usage_snapshot(
    cid: str,
    snap: StepUsageSnapshot,
    *,
    select_transcript_fn: Callable[[str], Path | None] | None = None,
    snapshot_factory: Callable[..., StepUsageSnapshot] | None = None,
    max_tail_bytes: int = 262144,
) -> StepUsageSnapshot:
    if (
        snap.last_step_usage is not None
        or not cid
        or select_transcript_fn is None
        or type(max_tail_bytes) is not int
        or max_tail_bytes <= 0
    ):
        return snap
    try:
        path = select_transcript_fn(cid)
    except (OSError, TypeError, ValueError):
        return snap
    if path is None:
        return snap
    usage = _best_planner_usage(_read_tail_lines(path, max_tail_bytes))
    if usage is None:
        return snap
    factory = snapshot_factory or RecoveredUsageSnapshot
    return cast(
        StepUsageSnapshot,
        factory(
            last_step_usage=usage,
            turn_output_tokens_sum=snap.turn_output_tokens_sum,
            observed_planner_steps=max(1, snap.observed_planner_steps),
            observed_planner_steps_saturated=snap.observed_planner_steps_saturated,
            completeness=snap.completeness,
            invalid_records_count=snap.invalid_records_count,
        ),
    )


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
) -> StepUsageSnapshot:
    empty_snap, cid_re, select_fn, snap_cls = deps
    cid = preserve_source_cid(out, run, cid_re=cid_re)
    base = cast(StepUsageSnapshot, snap) if hasattr(snap, "last_step_usage") else empty_snap
    if base.last_step_usage is None:
        return recover_step_usage_snapshot(
            cid,
            base,
            select_transcript_fn=select_fn,
            snapshot_factory=snap_cls,
        )
    return base
