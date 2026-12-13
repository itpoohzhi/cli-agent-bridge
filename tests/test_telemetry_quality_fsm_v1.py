"""W03: детерминированные L1-тесты pure zero-I/O quality и sink FSM."""

from __future__ import annotations

import ast
import math
import os
import time
from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.telemetry_ack_store import resume_offset, save_ack_cursor
from core.telemetry_contracts import QualityReport, SinkAckCursor, SinkName, SinkState
from core.telemetry_quality import audit_quality_batch, build_event_identity, classify_error_and_rate_limit, coerce_ts_epoch, redact_sensitive_text
from core.telemetry_sink_fsm import SinkFsmEvent, SinkFsmSnapshot, transition
from core.telemetry_spool_common import build_segment_key, is_provisional_segment_key

_ROOT = Path(__file__).resolve().parents[1]
_FORBIDDEN_IMPORTS = frozenset({"os", "pathlib", "io", "sqlite3", "duckdb", "threading", "urllib", "subprocess", "socket"})


def _assert_zero_io_and_limits(rel: str, max_loc: int) -> None:
    source = (_ROOT / rel).read_text(encoding="utf-8")
    assert len(source.splitlines()) <= max_loc
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source, filename=rel)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".", 1)[0])
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.end_lineno is not None and node.end_lineno - node.lineno + 1 <= 40
            assert len(node.args.posonlyargs) + len(node.args.args) + len(node.args.kwonlyargs) <= 5
        if isinstance(node, ast.AnnAssign):
            assert not any(isinstance(part, ast.Name) and part.id == "dict" for part in ast.walk(node.annotation))
    assert imported.isdisjoint(_FORBIDDEN_IMPORTS), f"Forbidden I/O import in {rel}: {imported}"


def test_bnd02_zero_io_imports_and_module_limits() -> None:
    """BND-02/CLM-07: оба Layer 1 модуля pure и укладываются в бюджет."""
    _assert_zero_io_and_limits("core/telemetry_quality.py", 230)
    _assert_zero_io_and_limits("core/telemetry_sink_fsm.py", 220)


@pytest.mark.parametrize(
    ("raw_epoch", "expected", "coerced"),
    [(-1.0, 1_704_067_200.0, True), (0.0, 1_704_067_200.0, True),
     (math.nan, 1_704_067_200.0, True), (math.inf, 1_704_067_200.0, True), (-math.inf, 1_704_067_200.0, True),
     (1e20, 1_704_067_200.0, True), (4_102_444_801.0, 1_704_067_200.0, True),
     (1.0, 1.0, False), (4_102_444_800.0, 4_102_444_800.0, False)],
)
def test_ts_epoch_boundaries(raw_epoch: float, expected: float, coerced: bool) -> None:
    """REQ-06: битый epoch коэрсится из ISO, валидный не изменяется."""
    assert coerce_ts_epoch(raw_epoch, "2024-01-01T00:00:00Z", 42.0) == (expected, coerced)


def test_ts_iso_offset_and_safe_fallback() -> None:
    """REQ-06: offset трактуется как UTC, битый ISO/fallback не дают NaN/Inf."""
    assert coerce_ts_epoch(0.0, "2024-01-01T03:00:00+03:00") == (1_704_067_200.0, True)
    assert coerce_ts_epoch(0.0, "not-a-date", 123.5) == (123.5, True)
    assert coerce_ts_epoch(0.0, "not-a-date", math.nan) == (0.0, True)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Bearer canary-token", "[REDACTED]"), ("sk-abcdef123456", "[REDACTED]"),
        ("AIzaSyA1234567890", "[REDACTED]"), ("apiKey=abc123", "[REDACTED]"),
        ('password="two words"', "[REDACTED]"), ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature", "[REDACTED]"),
        ("ordinary upstream error", "ordinary upstream error"),
    ],
)
def test_secret_canaries(raw: str, expected: str) -> None:
    """NFR-08: канарейки заменяются маркером, обычный текст сохраняется."""
    cleaned, changed = redact_sensitive_text(raw)
    assert cleaned == expected and changed is (raw != expected)


@pytest.mark.parametrize(
    ("status", "raw", "expected", "is_502"),
    [
        (502, "weekly rate limit exceeded", "rate_limit_502", True), (502, "quota exhausted", "rate_limit_502", True),
        (502, "upstream unavailable", "bad_gateway", True), (429, "too many requests", "rate_limit_429", False),
        (500, "Bearer abc123", "[REDACTED]", False), (400, "http_400", "http_400", False),
    ],
)
def test_error_classification(status: int, raw: str, expected: str, is_502: bool) -> None:
    """OPEN-07: 502/429 классифицируются явно, сырые секреты не выходят."""
    assert classify_error_and_rate_limit(status, raw) == (expected, is_502)


def test_event_identity_is_canonical_and_unambiguous() -> None:
    """REQ-04: hash не зависит от порядка и не сливает разные пары ключ/значение."""
    fields = (("b", "2"), ("a", "1"))
    identity = build_event_identity("bridge", "event-1", fields)
    assert identity == build_event_identity("bridge", "event-1", tuple(reversed(fields)))
    assert (identity.source_id, identity.event_id) == ("bridge", "event-1") and len(identity.payload_hash) == 64
    assert identity.payload_hash != build_event_identity("bridge", "event-1", (("a", "2"),)).payload_hash
    assert build_event_identity("bridge", "event-1", (("a", "bc"),)).payload_hash != build_event_identity("bridge", "event-1", (("ab", "c"),)).payload_hash


def _row(ts: object, iso: str = "", status: int = 200, error: str = "", digest: object = None) -> Mapping[str, object]:
    return {"ts_epoch": ts, "ts_iso": iso, "status_code": status, "raw_error": error, "history_digest_prefix": digest}


def test_quality_audit_counts_and_preserves_iso() -> None:
    """REQ-06: аудит считает коэрцию/редакцию/лимиты/digest и не мутирует строки."""
    rows = (
        _row(math.nan, "2024-01-01T00:00:00Z", 502, "rate limit Bearer abc123", "abc"),
        _row(1_704_067_200.0, "2024-01-01T00:00:00Z", 502, "bad gateway", ""),
        _row(1e20, "not-a-date", 429, "password=hunter2", None),
        _row(1.0, "", 200, "", "def"),
    )
    before = tuple(str(row.get("ts_iso")) for row in rows)
    assert audit_quality_batch(rows) == QualityReport(
        coerced_ts_count=2, redacted_error_count=2, rate_limited_502_count=1,
        digest_present_count=2, digest_total_count=4,
    )
    assert tuple(str(row.get("ts_iso")) for row in rows) == before and audit_quality_batch(()) == QualityReport()


@pytest.mark.parametrize(
    "raw",
    [
        "password=\"prefix'CANARY_SECRET\"", "password='prefix\"CANARY_SECRET'",
        '{"password": "prefix\\"CANARY_SECRET", "ok": 1}',
        '{"msg": "{\\"password\\": \\"prefix\\\\\\"CANARY_SECRET\\", \\"ok\\": 1}"}',
        "password=\"unclosed'CANARY_SECRET", "password=unquoted'CANARY_SECRET",
        'password=unquoted"CANARY_SECRET', "Authorization: Bearer prefix'CANARY_SECRET",
    ],
)
def test_redact_and_classify_500_never_leak_quoted_or_escaped_secrets(raw: str) -> None:
    """RW-020: вложенные/экранированные кавычки и неоднозначные значения не пропускают хвост секрета."""
    cleaned, changed = redact_sensitive_text(raw)
    assert changed is True and "CANARY_SECRET" not in cleaned and "[REDACTED]" in cleaned
    err_type, is_502 = classify_error_and_rate_limit(500, raw)
    assert is_502 is False and "CANARY_SECRET" not in err_type


@pytest.mark.parametrize(
    ("raw", "forbidden"),
    [
        (r"\'password\': \'alpha beta\'", ("alpha", "beta")), (r"\'api_key\': \'part1,part2\'", ("part1", "part2")),
        (r"{'msg': '\'password\': \'prefix\\\'CANARY_SECRET\', \'ok\': 1}", ("prefix", "CANARY_SECRET")),
        ('{"msg": "{\\"password\\": \\"unclosed CANARY_SECRET", "ok": 1}', ("unclosed", "CANARY_SECRET")),
        (r"{'msg': '\'password\': \'unclosed CANARY_SECRET', 'ok': 1}", ("unclosed", "CANARY_SECRET")),
        (r'\"password\": \"alpha \\\nCANARY_SECRET\"', ("alpha", "CANARY_SECRET")),
        (r"\'password\': \'alpha \\\nCANARY_SECRET\'", ("alpha", "CANARY_SECRET")),
        ('password="alpha beta\\', ("alpha", "beta")), ("password='alpha beta\\", ("alpha", "beta")),
        ('password="alpha \nbeta"', ("alpha", "beta")), ("password='alpha \nbeta'", ("alpha", "beta")),
        ('\\"password\\": \\"alpha beta\\', ("alpha", "beta")), ("\\'password\\': \\'alpha beta\\", ("alpha", "beta")),
    ],
)
def test_rw011_escaped_single_quotes_multiline_and_trailing_backslash(raw: str, forbidden: tuple[str, ...]) -> None:
    """RW-011: escaped single quotes, multiline values, and trailing backslash leak zero canary tail."""
    cleaned, changed = redact_sensitive_text(raw)
    assert changed is True and "[REDACTED]" in cleaned
    err_type, is_502 = classify_error_and_rate_limit(500, raw)
    assert is_502 is False and all(tok not in cleaned and tok not in err_type for tok in forbidden)


@pytest.mark.parametrize("huge_ts", [10**400, -(10**400)])
def test_huge_int_ts_epoch_coerced_without_overflow(huge_ts: int) -> None:
    """RW-022: гигантские int (10**400, -10**400) не вызывают OverflowError и коэрсятся из ts_iso."""
    assert coerce_ts_epoch(huge_ts, "2024-01-01T00:00:00Z") == (1_704_067_200.0, True)
    report = audit_quality_batch((_row(huge_ts, "2024-01-01T00:00:00Z", 200, "", "abc"),))
    assert report.coerced_ts_count == 1 and report.digest_present_count == 1


def test_build_segment_key_immutable_provisional_and_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """RW-007: неизменяемый SegmentKey (без st_ctime_ns), provisional до \n, защита от traversal/FIFO."""
    seg = tmp_path / f"spool-s-{os.getpid()}-000001.ndjson"
    _ = seg.write_bytes(b'{"id":1')
    k0 = build_segment_key(str(tmp_path), seg.name)
    assert is_provisional_segment_key(k0) and k0.first_line_sha256 == ""
    with seg.open("ab") as fh:
        _ = fh.write(b"}\n")
    k1 = build_segment_key(str(tmp_path), seg.name)
    assert not is_provisional_segment_key(k1) and k1.segment_uid != k0.segment_uid
    save_ack_cursor(str(tmp_path), SinkAckCursor(SinkName.DB, k1, seg.stat().st_size, "e1", SinkState.ACTIVE))
    with seg.open("ab") as fh:
        _ = fh.write(b'{"id":2}\n')
    os.chmod(seg, 0o640)
    k2 = build_segment_key(str(tmp_path), seg.name)
    assert k2 == k1 and resume_offset(str(tmp_path), SinkName.DB, k2) == len(b'{"id":1}\n')
    real_fstat, seg_mode = os.fstat, seg.stat().st_mode
    monkeypatch.setattr(os, "fstat", lambda fd: SimpleNamespace(st_mode=real_fstat(fd).st_mode, st_dev=7, st_ino=9, st_ctime_ns=time.time_ns()))
    monkeypatch.setattr(os, "lstat", lambda _p: SimpleNamespace(st_mode=seg_mode, st_dev=7, st_ino=9))
    kl1, kl2 = build_segment_key(str(tmp_path), seg.name), build_segment_key(str(tmp_path), seg.name)
    assert kl1.created_ns == 0 and kl1 == kl2
    monkeypatch.undo()
    _ = seg.write_bytes(b'{"id":999}\n')
    assert build_segment_key(str(tmp_path), seg.name).segment_uid != k1.segment_uid
    os.mkfifo(tmp_path / "spool-fifo.ndjson")
    for bad in ("../escape.ndjson", "spool-fifo.ndjson"):
        with pytest.raises(OSError):
            _ = build_segment_key(str(tmp_path), bad)


def _snap(
    state: SinkState = SinkState.ACTIVE, *, epoch: int = 3, errors: int = 0, retry: float = 0.0, sink: SinkName = SinkName.USAGE_JSONL,
) -> SinkFsmSnapshot:
    return SinkFsmSnapshot(sink, state, epoch, errors, retry)


def _evt(kind: str = "write", *, epoch: int = 3, now: float = 100.0, overflow: bool = False) -> SinkFsmEvent:
    return SinkFsmEvent(kind, epoch, now, overflow)


def test_fsm_disabled_enable_disable_and_stale_epoch() -> None:
    """F-FSM-I3: stale epoch отклоняется без мутации, новый epoch принимается."""
    disabled = _snap(SinkState.DISABLED)
    rejected = transition(disabled, _evt())
    assert not rejected.accepted and rejected.next_snapshot is disabled
    active = transition(disabled, _evt("enable")).next_snapshot
    assert active.state is SinkState.ACTIVE
    stale = transition(active, _evt("error", epoch=2))
    assert not stale.accepted and stale.next_snapshot is active
    newer = transition(active, _evt("error", epoch=4))
    assert newer.accepted and newer.next_snapshot.epoch == 4 and newer.next_snapshot.state is SinkState.RETRY_BACKOFF
    assert transition(active, _evt("disable")).next_snapshot.state is SinkState.DISABLED


def test_fsm_exponential_backoff_and_retry_boundary() -> None:
    """NFR-03: backoff растёт, ранняя запись отклоняется, due-запись восстанавливает sink."""
    first = transition(_snap(), _evt("error")).next_snapshot
    assert (first.state, first.consecutive_errors, first.next_retry_epoch) == (SinkState.RETRY_BACKOFF, 1, 100.5)
    second = transition(first, _evt("error")).next_snapshot
    assert (second.consecutive_errors, second.next_retry_epoch) == (2, 101.0)
    early = transition(second, _evt(now=100.999))
    assert not early.accepted and early.next_snapshot is second
    due = transition(second, _evt(now=101.0))
    assert due.accepted and due.next_snapshot.state is SinkState.ACTIVE
    healthy = transition(due.next_snapshot, _evt("success", now=101.1)).next_snapshot
    assert (healthy.consecutive_errors, healthy.next_retry_epoch) == (0, 0.0)


def test_fsm_backoff_is_capped() -> None:
    """NFR-03: повторные ошибки не могут превысить потолок backoff."""
    snap = _snap()
    for _ in range(10):
        snap = transition(snap, _evt("error")).next_snapshot
    assert (snap.consecutive_errors, snap.next_retry_epoch) == (10, 130.0)


def test_fsm_overflow_isolated_and_recoverable() -> None:
    """NFR-03: overflow фиксирует gap, backoff продолжается, success восстанавливает ACTIVE."""
    overflow = transition(_snap(), _evt(overflow=True))
    assert overflow.accepted and overflow.record_gap
    assert (overflow.next_snapshot.state, overflow.next_snapshot.next_retry_epoch) == (SinkState.DEGRADED_OVERFLOW, 100.5)
    failed = transition(overflow.next_snapshot, _evt("error", now=101.0))
    assert (failed.next_snapshot.state, failed.next_snapshot.consecutive_errors, failed.next_snapshot.next_retry_epoch) == (SinkState.DEGRADED_OVERFLOW, 2, 102.0)
    recovered = transition(failed.next_snapshot, _evt("success", now=102.0))
    assert recovered.accepted and not recovered.record_gap and recovered.next_snapshot.state is SinkState.ACTIVE
    assert recovered.next_snapshot.consecutive_errors == 0


@pytest.mark.parametrize("state", [SinkState.ACTIVE, SinkState.RETRY_BACKOFF, SinkState.DEGRADED_OVERFLOW])
def test_fsm_strict_quiesce_barrier(state: SinkState) -> None:
    """NFR-06: LIVE -> QUIESCING -> QUIESCED; после барьера записи только drop."""
    quiescing = transition(_snap(state, errors=2, retry=150.0), _evt("quiesce"))
    assert quiescing.accepted and quiescing.next_snapshot.state is SinkState.QUIESCING
    blocked = transition(quiescing.next_snapshot, _evt())
    assert not blocked.accepted and not blocked.drop_after_quiesce and blocked.next_snapshot is quiescing.next_snapshot
    quiesced = transition(quiescing.next_snapshot, _evt("quiesced")).next_snapshot
    assert quiesced.state is SinkState.QUIESCED
    dropped = transition(quiesced, _evt(epoch=4))
    assert not dropped.accepted and dropped.drop_after_quiesce and dropped.next_snapshot is quiesced
    assert not transition(quiesced, _evt("enable", epoch=4)).accepted


def test_fsm_dto_are_frozen() -> None:
    """F-FSM-I1: snapshot/event/decision неизменяемы."""
    snap, event = _snap(), _evt()
    decision = transition(snap, event)
    for obj, attr in ((snap, "epoch"), (event, "epoch"), (decision, "accepted")):
        with pytest.raises(FrozenInstanceError, match="cannot assign to field"):
            setattr(obj, attr, 0)


def test_redact_sensitive_text_linear_time_no_redos() -> None:
    """CWE-1333: редакция линейна по времени и сохраняет маскирование URL-учёток."""
    t0 = time.perf_counter()
    plain, plain_changed = redact_sensitive_text("a" * 50_000)
    cleaned, url_changed = redact_sensitive_text("https://" + "a" * 50_000 + " https://user:secret@host/x")
    bearer_clean, bearer_changed = redact_sensitive_text("Bearer " + "a" * 50_000)
    assert time.perf_counter() - t0 < 0.5
    assert plain == "a" * 50_000 and plain_changed is False
    assert url_changed is True and "user:secret@" not in cleaned and "https://[REDACTED]@host/x" in cleaned
    assert bearer_changed is True and bearer_clean == "[REDACTED]"
