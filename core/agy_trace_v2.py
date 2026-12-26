from __future__ import annotations

# Канонический контракт корреляционной трассировки v2 (agy-trace/2).

import json
import os
import re
import secrets
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal, TypeAlias

FLAG_AGY_TRACE_V2: Final[str] = "BRIDGE_AGY_TRACE_V2_ENABLED"
CORRELATION_HEADER: Final[str] = "X-Correlation-Id"
CANONICAL_HOPS: Final[tuple[str, ...]] = ("client", "bridge", "gateway", "egress", "georouter", "upstream")
_CID_TOKEN_BYTES: Final[int] = 12  # 96-bit entropy
_CID_MAX_LEN: Final[int] = 64  # Shared W08/W09/W10 contract v2
CORRELATION_ID_RE: Final[re.Pattern[str]] = re.compile(rf"^[A-Za-z0-9_.-]{{1,{_CID_MAX_LEN}}}$")
TRACE_SCHEMA_V2: Final[str] = "agy-trace/2"
_TRUTHY_FLAGS: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
HopStatus: TypeAlias = Literal["observed", "not_reached", "missing"]

@dataclass(frozen=True, slots=True)
class HopRecord:
    """Запись одного хопа канонической трассировки."""
    correlation_id: str
    hop: str
    status: HopStatus
    start_ns: int | None = None
    first_byte_ns: int | None = None
    end_ns: int | None = None
    dur_ms: float | None = None
    ttft_ms: float | None = None
    http_status: int | None = None
    detail: str | None = None
    model: str | None = None
    client: str | None = None
@dataclass(frozen=True, slots=True)
class ExpectedOperation:
    """Ожидаемая операция для строгой сборки хопов по correlation_id."""
    correlation_id: str
    model: str
    client: str
    expected_hops: tuple[str, ...] = CANONICAL_HOPS
    not_reached_hops: frozenset[str] = frozenset()
@dataclass(frozen=True, slots=True)
class JoinedTrace:
    """Собранная трасса операции с явным разделением observed/not_reached/missing."""
    correlation_id: str
    model: str
    client: str
    hops: dict[str, HopRecord]
    complete: bool
    missing_hops: tuple[str, ...]
    not_reached_hops: tuple[str, ...]
    false_join_rejected: int
@dataclass(frozen=True, slots=True)
class CellCoverage:
    """Статистика покрытия трассировки для ячейки model:client."""
    cell: str
    total_ops: int
    covered_ops: int
    covered_pct: float
    missing_hops_total: int
    not_reached_hops_total: int
@dataclass(frozen=True, slots=True)
class CoverageReport:
    """Сводный отчёт покрытия трассировки по всем ячейкам."""
    cells: dict[str, CellCoverage]
    total_ops: int
    false_joins: int
    min_cell_pct: float
    rejected_conflicts: int = 0

def is_bridge_trace_v2_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Возвращает True только при явном включении BRIDGE_AGY_TRACE_V2_ENABLED."""
    source = os.environ if env is None else env
    raw = source.get(FLAG_AGY_TRACE_V2, "")
    return raw.strip().lower() in _TRUTHY_FLAGS

def validate_correlation_id(raw: object) -> str | None:
    """Валидирует correlation_id: снимает только пробелы/табы и отклоняет CR/LF."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip(" \t")
    if not candidate or "\n" in candidate or "\r" in candidate:
        return None
    return candidate if CORRELATION_ID_RE.fullmatch(candidate) is not None else None

def generate_correlation_id(prefix: str = "cid") -> str:
    """Генерирует криптостойкий correlation_id, соответствующий CORRELATION_ID_RE."""
    token = secrets.token_hex(_CID_TOKEN_BYTES)
    clean_prefix = validate_correlation_id(prefix)
    if clean_prefix is None:
        return f"cid-{token}"
    max_prefix_len = _CID_MAX_LEN - 1 - len(token)
    return f"{clean_prefix[:max_prefix_len]}-{token}"

def extract_or_create_correlation_id(headers: Mapping[str, str] | None) -> tuple[str, bool]:
    """Извлекает X-Correlation-Id без учёта регистра или создаёт новый."""
    if headers is not None:
        target = CORRELATION_HEADER.lower()
        for key, value in headers.items():
            if key.lower() != target:
                continue
            validated = validate_correlation_id(value)
            if validated is not None:
                return validated, True
    return generate_correlation_id(), False

def duration_ms(start_ns: int | None, end_ns: int | None) -> float | None:
    """Вычисляет длительность в миллисекундах без подмены отсутствующих значений на 0.0."""
    if start_ns is None or end_ns is None or end_ns < start_ns:
        return None
    return (end_ns - start_ns) / 1_000_000.0

class TraceSpan:
    """Монотонный спан одного хопа трассировки."""
    __slots__ = ("correlation_id", "hop", "model", "client", "lease_id", "_clock_ns", "start_ns", "first_byte_ns", "end_ns")

    def __init__(self, correlation_id: str, hop: str, *, model: str | None = None, client: str | None = None, clock_ns: Callable[[], int] = time.monotonic_ns) -> None:
        valid_cid = validate_correlation_id(correlation_id)
        if valid_cid is None:
            raise ValueError("Invalid correlation_id")
        if not hop or not hop.strip():
            raise ValueError("hop must be a non-empty string")
        self.correlation_id: str = valid_cid
        self.hop: str = hop
        self.model: str | None = model
        self.client: str | None = client
        self.lease_id: str | None = None
        self._clock_ns: Callable[[], int] = clock_ns
        self.start_ns: int = clock_ns()
        self.first_byte_ns: int | None = None
        self.end_ns: int | None = None

    @classmethod
    def start(cls, correlation_id: str, hop: str, *, model: str | None = None, client: str | None = None, clock_ns: Callable[[], int] = time.monotonic_ns) -> TraceSpan:
        """Создаёт и запускает спан хопа на заданных монотонных часах."""
        return cls(correlation_id, hop, model=model, client=client, clock_ns=clock_ns)

    def bind_lease(self, lease_id: str) -> None:
        """Однократно привязывает спан к идентификатору аренды шлюза."""
        if not lease_id:
            raise ValueError("lease_id must be non-empty")
        if self.lease_id is not None and self.lease_id != lease_id:
            raise ValueError("span is already bound to a different lease")
        self.lease_id = lease_id

    def mark_first_byte(self) -> None:
        """Идемпотентно фиксирует момент первого байта только один раз."""
        if self.first_byte_ns is None and self.end_ns is None:
            self.first_byte_ns = self._clock_ns()

    def finish(self, http_status: int | None = None, detail: str | None = None) -> HopRecord:
        """Завершает спан и возвращает observed HopRecord с монотонными метриками."""
        if self.end_ns is None:
            self.end_ns = self._clock_ns()
        return HopRecord(
            correlation_id=self.correlation_id, hop=self.hop, status="observed", start_ns=self.start_ns,
            first_byte_ns=self.first_byte_ns, end_ns=self.end_ns, dur_ms=duration_ms(self.start_ns, self.end_ns),
            ttft_ms=duration_ms(self.start_ns, self.first_byte_ns), http_status=http_status, detail=detail,
            model=self.model, client=self.client,
        )

def _str_conflict(left: str | None, right: str | None) -> bool:
    """Возвращает True, если обе непустые метки заданы и различаются."""
    return bool(left) and bool(right) and left != right
def _has_meta_conflict(op: ExpectedOperation, rec: HopRecord, existing: HopRecord | None) -> bool:
    """Проверяет конфликт model/client записи с операцией или первой записью."""
    if _str_conflict(op.model, rec.model) or _str_conflict(op.client, rec.client):
        return True
    if existing is None:
        return False
    return _str_conflict(existing.model, rec.model) or _str_conflict(existing.client, rec.client)
def _synthesize_hop(op: ExpectedOperation, hop: str, status: HopStatus) -> HopRecord:
    """Синтезирует запись not_reached/missing с None во всех таймингах."""
    return HopRecord(correlation_id=op.correlation_id, hop=hop, status=status, model=op.model, client=op.client)
def _sanitize_not_reached(op: ExpectedOperation, hop: str, rec: HopRecord | None) -> HopRecord:
    """Нормализует запись not_reached, гарантируя отсутствие фиктивных таймингов."""
    if rec is None:
        return _synthesize_hop(op, hop, "not_reached")
    return HopRecord(
        correlation_id=op.correlation_id, hop=hop, status="not_reached",
        http_status=rec.http_status, detail=rec.detail,
        model=rec.model if rec.model is not None else op.model,
        client=rec.client if rec.client is not None else op.client,
    )
@dataclass(slots=True)
class _OpIndex:
    observed: dict[str, HopRecord]
    not_reached: dict[str, HopRecord]
    conflicts: set[str]
    rejected: int = 0
def _record_single_hop(op: ExpectedOperation, idx: _OpIndex, rec: HopRecord) -> None:
    hop = rec.hop
    if rec.status == "observed":
        if hop in op.not_reached_hops or hop in idx.not_reached:
            idx.conflicts.add(hop)
        elif hop not in idx.observed:
            idx.observed[hop] = rec
    elif rec.status == "not_reached":
        if hop in idx.observed:
            idx.conflicts.add(hop)
        idx.not_reached.setdefault(hop, rec)
def _index_records_for_op(op: ExpectedOperation, op_records: Sequence[HopRecord]) -> _OpIndex:
    """Индексирует валидные записи операции по хопам и считает отклонённые конфликты."""
    idx = _OpIndex(observed={}, not_reached={}, conflicts=set())
    meta_rejected = 0
    for rec in op_records:
        existing = idx.observed.get(rec.hop) or idx.not_reached.get(rec.hop)
        if _has_meta_conflict(op, rec, existing):
            meta_rejected += 1
        else:
            _record_single_hop(op, idx, rec)
    idx.rejected = len(idx.conflicts) + meta_rejected
    return idx

def _join_single_op(op: ExpectedOperation, op_records: Sequence[HopRecord]) -> JoinedTrace:
    """Собирает JoinedTrace для одной ожидаемой операции."""
    idx = _index_records_for_op(op, op_records)
    hops: dict[str, HopRecord] = {}
    missing: list[str] = []
    not_reached: list[str] = []
    for hop in op.expected_hops:
        if hop in op.not_reached_hops or hop in idx.not_reached:
            hops[hop] = _sanitize_not_reached(op, hop, idx.not_reached.get(hop))
            not_reached.append(hop)
        elif hop in idx.observed:
            hops[hop] = idx.observed[hop]
        else:
            hops[hop] = _synthesize_hop(op, hop, "missing")
            missing.append(hop)
    complete = not missing and not (idx.conflicts & set(op.expected_hops))
    return JoinedTrace(op.correlation_id, op.model, op.client, hops, complete, tuple(missing), tuple(not_reached), idx.rejected)

def _build_ambiguous_trace(op: ExpectedOperation, rejected: int) -> JoinedTrace:
    hops = {hop: _synthesize_hop(op, hop, "missing") for hop in op.expected_hops}
    return JoinedTrace(op.correlation_id, op.model, op.client, hops, False, tuple(op.expected_hops), (), rejected)

def _group_records_by_cid(ops: Sequence[ExpectedOperation], records: Sequence[HopRecord]) -> dict[str, list[HopRecord]]:
    known = {op.correlation_id for op in ops if validate_correlation_id(op.correlation_id) == op.correlation_id}
    by_cid: dict[str, list[HopRecord]] = {cid: [] for cid in known}
    for rec in records:
        cid = validate_correlation_id(rec.correlation_id)
        if cid is not None and cid == rec.correlation_id and cid in by_cid:
            by_cid[cid].append(rec)
    return by_cid

def join_trace_hops(ops: Sequence[ExpectedOperation], records: Sequence[HopRecord]) -> list[JoinedTrace]:
    """Строго объединяет записи хопов с операциями только по точному correlation_id."""
    cid_counts = Counter(op.correlation_id for op in ops)
    by_cid = _group_records_by_cid(ops, records)
    return [
        _build_ambiguous_trace(op, len(by_cid.get(op.correlation_id, []))) if cid_counts[op.correlation_id] > 1
        else _join_single_op(op, by_cid.get(op.correlation_id, []))
        for op in ops
    ]

def meets_coverage_threshold(cell: CellCoverage, num: int = 99, den: int = 100) -> bool:
    """Проверяет порог покрытия ячейки точной целочисленной арифметикой."""
    return den > 0 and cell.total_ops > 0 and den * cell.covered_ops >= num * cell.total_ops

def _format_cell_key(pair: tuple[str, str]) -> str:
    m, c = pair
    return json.dumps([m, c], separators=(",", ":")) if (":" in m or ":" in c) else f"{m}:{c}"

def _build_cell_coverage(cell: str, cell_traces: Sequence[JoinedTrace]) -> CellCoverage:
    """Вычисляет статистику покрытия для одной ячейки model:client."""
    total_ops = len(cell_traces)
    covered_ops = sum(1 for t in cell_traces if t.complete)
    covered_pct = (100.0 * covered_ops / total_ops) if total_ops else 0.0
    missing_total = sum(len(t.missing_hops) for t in cell_traces)
    return CellCoverage(cell, total_ops, covered_ops, covered_pct, missing_total, sum(len(t.not_reached_hops) for t in cell_traces))

def _is_false_observed_hop(trace: JoinedTrace, hop_key: str, rec: HopRecord, dup_cid: bool) -> bool:
    return dup_cid or rec.correlation_id != trace.correlation_id or rec.hop != hop_key or _str_conflict(trace.model, rec.model) or _str_conflict(trace.client, rec.client)
def _count_accepted_false_joins(traces: Sequence[JoinedTrace]) -> int:
    """Считает ошибочно принятые observed-записи в собранных трассах."""
    obs_cids = Counter(t.correlation_id for t in traces if any(r.status == "observed" for r in t.hops.values()))
    return sum(1 for tr in traces for k, r in tr.hops.items() if r.status == "observed" and _is_false_observed_hop(tr, k, r, obs_cids[tr.correlation_id] > 1))
def compute_coverage_report(traces: Sequence[JoinedTrace]) -> CoverageReport:
    """Агрегирует покрытие по ячейкам model:client и суммарные конфликты."""
    grouped: dict[tuple[str, str], list[JoinedTrace]] = {}
    for t in traces:
        grouped.setdefault((t.model, t.client), []).append(t)
    cells = {k: _build_cell_coverage(k, items) for p, items in grouped.items() for k in (_format_cell_key(p),)}
    rejected = sum(t.false_join_rejected for t in traces)
    erroneous_joins = _count_accepted_false_joins(traces)
    return CoverageReport(cells, len(traces), false_joins=erroneous_joins, min_cell_pct=min((c.covered_pct for c in cells.values()), default=0.0), rejected_conflicts=rejected)

__all__ = [
    "CANONICAL_HOPS", "CORRELATION_HEADER", "CORRELATION_ID_RE", "CellCoverage", "CoverageReport", "ExpectedOperation", "FLAG_AGY_TRACE_V2", "HopRecord", "HopStatus", "JoinedTrace",
    "TRACE_SCHEMA_V2", "TraceSpan", "compute_coverage_report", "duration_ms", "extract_or_create_correlation_id", "generate_correlation_id", "is_bridge_trace_v2_enabled", "join_trace_hops", "meets_coverage_threshold", "validate_correlation_id",
]
