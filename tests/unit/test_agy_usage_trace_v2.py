import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from adapters.agy_gateway_trace_v2 import LEASE_HEADER, GatewayTraceBinder, LeaseError
from core.agy_trace_v2 import (
    CANONICAL_HOPS, CORRELATION_HEADER, CoverageReport, ExpectedOperation,
    HopRecord, JoinedTrace, TraceSpan, compute_coverage_report,
    is_bridge_trace_v2_enabled, join_trace_hops,
)
from core.agy_usage_export_v2 import (
    SessionCounterKey, SessionUsageTracker, UsageExportContext,
    export_agy_usage_record_v2, is_agy_usage_v2_enabled, resolve_agy_egress_proxy,
)
from core.turn_usage import TurnUsage, UsageScope, UsageUpdate
from core.turn_usage_accumulator import UsageAccumulator
from tests.support.helium_tail_oracle_v2 import (
    DEFAULT_DATASET_PATH, OracleResult, TailSample, audit_helium_missing,
    compute_nearest_rank, compute_sql_nearest_rank, evaluate_helium_tail,
    load_helium_samples,
)

SOURCE = "agy_stream_json"


def test_usage_v2_off_preserves_legacy_rejection() -> None:
    assert is_agy_usage_v2_enabled({}) is False
    logs: list[str] = []
    accumulator = UsageAccumulator(log_fn=logs.append, v2_enabled=False)
    frame = UsageUpdate(100, 8, source=SOURCE, scope=UsageScope.SESSION_COUNTER)
    assert accumulator.observe(frame) is None
    assert accumulator.current is None
    assert accumulator.rejection_log_count == len(logs) == 1
    assert "usage_update_rejected" in logs[0]


def test_usage_v2_suppresses_session_counter_and_cache_excluded_advisory() -> None:
    logs: list[str] = []
    accumulator = UsageAccumulator(log_fn=logs.append, v2_enabled=True)
    step = UsageUpdate(
        2439, 27, cache_read_tokens=26878, reasoning_tokens=25,
        reported_total_tokens=2466, input_includes_cache=False, source=SOURCE,
    )
    result = UsageUpdate(
        31511, 64, cache_read_tokens=26878, reasoning_tokens=60,
        reported_total_tokens=31575, input_includes_cache=False, source=SOURCE,
        scope=UsageScope.SESSION_COUNTER,
    )
    expected = TurnUsage(29317, 27, 26878, None, 25, SOURCE)
    assert accumulator.observe(step) == expected
    accumulator.observe(result)
    assert accumulator.current == expected
    assert logs == []
    assert accumulator.suppressed_session_frames == 1
    assert accumulator.missing_reason is None

    mismatch = UsageAccumulator(log_fn=logs.append, v2_enabled=True)
    assert mismatch.observe(replace(step, reported_total_tokens=99999)) == expected
    assert any("usage_total_mismatch" in entry for entry in logs)


def test_usage_v2_session_tracker_corpus_clm09() -> None:
    tracker = SessionUsageTracker()
    key = SessionCounterKey("s1", 1)
    baseline = UsageUpdate(
        100, 20, cache_read_tokens=30, source=SOURCE, scope=UsageScope.SESSION_COUNTER,
    )
    advance = replace(baseline, input_tokens=140, output_tokens=29, cache_read_tokens=42)
    restart = replace(baseline, input_tokens=10, output_tokens=2, cache_read_tokens=1)
    assert tracker.observe_session_counter(key, baseline) == (None, "session_counter_without_baseline")
    assert tracker.observe_session_counter(key, advance) == (
        TurnUsage(40, 9, 12, None, None, SOURCE), None,
    )
    assert tracker.observe_session_counter(key, advance) == (None, "session_counter_duplicate")
    assert tracker.observe_session_counter(key, restart) == (None, "session_counter_reset")
    assert tracker.observe_session_counter(None, advance) == (None, "session_counter_without_baseline")


def test_usage_v2_export_missing_not_zero_and_status_mirror(tmp_path: Path) -> None:
    accumulator = UsageAccumulator(v2_enabled=True)
    missing = accumulator.export_v2(UsageExportContext(http_status=502, missing_reason="no_usage_frame"))
    not_reached = accumulator.export_v2(UsageExportContext(not_reached=True))
    assert missing.usage_missing_reason == "no_usage_frame"
    for record, state in ((missing, "missing"), (not_reached, "not_reached")):
        assert record.schema == "agy-usage/2"
        assert record.usage_state == state
        assert record.usage_present is False
        assert (
            record.prompt_tokens, record.completion_tokens, record.cached_tokens,
            record.cache_creation_tokens, record.reasoning_tokens, record.total_tokens,
        ) == (None, None, None, None, None, None)
    measured = export_agy_usage_record_v2(
        TurnUsage(10, 4, 3, 2, 1, SOURCE), UsageExportContext(http_status=200),
    )
    assert measured.usage_state == "measured"
    assert measured.usage_present is True
    assert measured.status == measured.http_status == 200
    assert (measured.prompt_tokens, measured.completion_tokens, measured.total_tokens) == (10, 4, 14)

    front = tmp_path / "front-status.json"
    assert resolve_agy_egress_proxy(
        {}, front_status_path=front, explicit_proxy=":10820 (xray SOCKS5)",
    ) == "unknown"
    front.write_text(json.dumps({
        "schema": "agy-egress-front-status/1",
        "route": "us", "protocol": "us-naive-quic", "backend": "127.0.0.1:10871",
    }), encoding="utf-8")
    assert resolve_agy_egress_proxy({}, front_status_path=front) == "us:us-naive-quic@127.0.0.1:10871"


def _cell_percentages(report: CoverageReport) -> list[float]:
    cells = report.cells
    return sorted(cell.covered_pct for cell in (cells.values() if isinstance(cells, Mapping) else cells))


def test_trace_clm08_six_cells_100_ops_and_threshold_boundary() -> None:
    ops = [
        ExpectedOperation(
            f"cid-{model}-{client}-{index:03d}", model, client,
            not_reached_hops=frozenset({"upstream"}) if index % 10 == 0 else frozenset(),
        )
        for model in ("helium", "neon", "hydrogen")
        for client in ("dsh", "hermes")
        for index in range(100)
    ]
    records = [
        HopRecord(
            op.correlation_id, hop, "not_reached" if hop in op.not_reached_hops else "observed",
            model=op.model, client=op.client,
        )
        for op in ops for hop in CANONICAL_HOPS
    ]
    report = compute_coverage_report(join_trace_hops(ops, records))
    assert report.total_ops == 600
    assert report.false_joins == 0
    assert _cell_percentages(report) == [100.0] * 6
    for count, pct, passes in ((1, 99.0, True), (2, 98.0, False)):
        affected = {op.correlation_id for op in ops[:count]}
        incomplete = [r for r in records if r.hop != "client" or r.correlation_id not in affected]
        report = compute_coverage_report(join_trace_hops(ops, incomplete))
        assert _cell_percentages(report) == [pct, *([100.0] * 5)]
        assert (report.min_cell_pct, report.false_joins) == (pct, 0)
        assert (report.min_cell_pct >= 99.0) is passes


def _hops_by_name(trace: JoinedTrace) -> dict[str, HopRecord]:
    hops: Mapping[str, HopRecord] = trace.hops
    return dict(hops)


def test_trace_zero_false_joins_on_identical_timestamps() -> None:
    a = ExpectedOperation(
        "cid-helium-dsh", "helium", "dsh", expected_hops=("client", "gateway", "upstream"),
        not_reached_hops=frozenset({"upstream"}),
    )
    b = ExpectedOperation("cid-neon-hermes", "neon", "hermes", expected_hops=("client", "bridge"))
    tick = 1_000_000
    a_client, b_client, b_bridge = (
        HopRecord(op.correlation_id, hop, "observed", start_ns=tick, end_ns=tick,
                  model=op.model, client=op.client)
        for op, hop in ((a, "client"), (b, "client"), (b, "bridge"))
    )
    unknown = replace(a_client, correlation_id="cid-unknown", hop="gateway")
    conflicting = replace(a_client, hop="gateway", model=b.model)
    joined = join_trace_hops([a, b], [a_client, b_client, b_bridge, unknown, conflicting])
    by_cid = {trace.correlation_id: trace for trace in joined}
    assert by_cid.keys() == {a.correlation_id, b.correlation_id}
    a_trace, b_trace = by_cid[a.correlation_id], by_cid[b.correlation_id]
    assert a_trace.complete is False
    assert b_trace.complete is True
    assert tuple(a_trace.missing_hops) == ("gateway",)
    assert tuple(a_trace.not_reached_hops) == ("upstream",)
    a_hops = _hops_by_name(a_trace)
    assert a_hops.keys() == {"client", "gateway", "upstream"}
    assert a_hops["client"] == a_client
    for hop, status in (("gateway", "missing"), ("upstream", "not_reached")):
        record = a_hops[hop]
        assert (record.correlation_id, record.status) == (a.correlation_id, status)
        assert (record.dur_ms, record.ttft_ms) == (None, None)
    assert _hops_by_name(b_trace) == {"client": b_client, "bridge": b_bridge}
    report = compute_coverage_report(joined)
    assert (report.false_joins, report.rejected_conflicts) == (0, 1)


def test_gateway_trace_binder_lifecycle_and_validation() -> None:
    tick = 1_000_000

    def clock_ns() -> int:
        return tick

    binder = GatewayTraceBinder(default_ttl_s=1.0, clock_ns=clock_ns, env={})
    cid, url = "cid-gateway-test", "http://127.0.0.1:8080"
    binding = binder.acquire(cid, url)
    lease = binding.lease_id
    assert binder.inject_headers({"x-correlation-id": "stale", "Accept": "application/json"}, lease) == {
        CORRELATION_HEADER: cid, LEASE_HEADER: lease, "Accept": "application/json",
    }
    assert binder.lookup(lease) == binding
    span = binder.start_gateway_span(lease)
    tick += 2_000_000
    span.mark_first_byte()
    tick += 3_000_000
    observed = binder.record_gateway_hop(lease, span, http_status=200)
    assert (observed.correlation_id, observed.hop, observed.status) == (cid, "gateway", "observed")
    assert (observed.http_status, observed.dur_ms, observed.ttft_ms) == (200, 5.0, 2.0)
    unreached = binder.start_gateway_span(lease)
    record = binder.record_gateway_hop(lease, unreached, not_reached=True)
    assert (record.correlation_id, record.hop, record.status) == (cid, "gateway", "not_reached")
    with pytest.raises(LeaseError):
        binder.record_gateway_hop(lease, TraceSpan.start(cid, "gateway", clock_ns=clock_ns))
    with pytest.raises(LeaseError):
        binder.record_gateway_hop(lease, TraceSpan.start("cid-other", "gateway", clock_ns=clock_ns))
    tick += 1_000_000_000
    assert binder.prune_expired() == 1
    assert binder.lookup(lease) is None
    assert binder.release(lease) is False
    active = binder.acquire(cid, url).lease_id
    assert binder.release(active) is True
    assert binder.release(active) is False
    for bad_url in ("http://user:pass@127.0.0.1:8080", "ftp://host"):
        with pytest.raises((LeaseError, ValueError)):
            binder.acquire(cid, bad_url)
    for bad_cid in ("cid-bad\rvalue", "cid-bad\nvalue"):
        with pytest.raises((LeaseError, ValueError)):
            binder.acquire(bad_cid, url)


def test_helium_tail_oracle_sql_python_exact_match_and_tiebreak(tmp_path: Path) -> None:
    rows = [
        {"model": "agy/gemini-helium", "elapsed_ms": ms, "request_id": req,
         "http_status": status, "usage_present": present, "prompt_tokens": prompt}
        for ms, req, status, present, prompt in (
            (2500.4, "req-z", 503, False, None), (1000, "req-start", 200, True, 0),
            (2500.4, "req-a", 429, False, 0), (9900.6, "req-max", 200, True, 9),
            (None, "req-null", 200, False, 0), (True, "req-bool", 200, False, 0),
        )
    ]
    rows.append({"model": "gemini-neon", "elapsed_ms": 30, "request_id": "req-neon"})
    path = tmp_path / "usage.jsonl"
    path.write_text("\n\n".join(map(json.dumps, rows)), encoding="utf-8")
    samples = load_helium_samples(path)
    assert samples == [
        TailSample(2500.4, "req-z"), TailSample(1000, "req-start"),
        TailSample(2500.4, "req-a"), TailSample(9900.6, "req-max"),
    ]
    assert compute_nearest_rank(samples, 0.49) == (2.5, "req-a", 9.901)
    assert compute_sql_nearest_rank(samples, 0.49) == (2.5, "req-a", 9.901)
    assert evaluate_helium_tail(samples, 0.49) == OracleResult(4, 2.5, 2.5, "req-a", "req-a", 9.901, True)
    assert audit_helium_missing(path) == dict(
        total=4, usage_present_true=2, usage_present_false=2, zero_prompt_on_missing=1,
    )


def test_helium_tail_oracle_live_snapshot() -> None:
    if not DEFAULT_DATASET_PATH.is_file():
        pytest.skip(f"Helium snapshot unavailable at {DEFAULT_DATASET_PATH}")
    result = evaluate_helium_tail(load_helium_samples())
    assert result.n == 327
    assert result.sql_p99_s == result.py_p99_s == 696.575
    assert result.boundary_req_id == result.sql_boundary_req_id == "req_525f0b1e1f00"
    assert result.max_s == 1522.649
    assert result.exact_match is True
    audit = audit_helium_missing()
    assert audit["usage_present_false"] == 74
    assert audit["zero_prompt_on_missing"] == 0


def test_flag_defaults_off_zero_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_AGY_USAGE_V2_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_AGY_TRACE_V2_ENABLED", "1")
    assert is_agy_usage_v2_enabled() is True
    assert is_bridge_trace_v2_enabled() is True
    assert is_agy_usage_v2_enabled({}) is False
    assert is_bridge_trace_v2_enabled({}) is False
    assert resolve_agy_egress_proxy({}) == "unknown"
    key, url = "BRIDGE_AGY_TRACE_LEASE_TTL_S", "http://127.0.0.1:1"
    monkeypatch.setenv(key, "7")
    for env, ttl in ((None, 7), ({key: "12"}, 12), ({key: "   "}, 1800), ({}, 1800)):
        binder = GatewayTraceBinder(clock_ns=lambda: 0, env=env)
        assert binder.acquire(f"cid-{ttl}", url).expires_ns == ttl * 1_000_000_000
    with pytest.raises(LeaseError):
        GatewayTraceBinder(env={key: "bad"})
