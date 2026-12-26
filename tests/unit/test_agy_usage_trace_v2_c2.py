from __future__ import annotations

from pathlib import Path

import pytest

from adapters.agy_gateway_trace_v2 import GatewayTraceBinder, LeaseError
from core.agy_trace_v2 import (
    CellCoverage, ExpectedOperation, HopRecord, TraceSpan,
    compute_coverage_report, join_trace_hops, meets_coverage_threshold,
)
from core.agy_usage_export_v2 import (
    SessionCounterKey, SessionUsageTracker, UsageExportContext,
    export_agy_usage_record_v2, resolve_agy_egress_proxy,
)
from core.turn_usage import TurnUsage, UsageScope, UsageUpdate
from core.turn_usage_accumulator import UsageAccumulator

SOURCE = "agy_stream_json"


def _session_frame(
    inp: int, out: int, *, cache_read: int | None = None, input_includes_cache: bool = True,
) -> UsageUpdate:
    return UsageUpdate(
        inp, out, cache_read_tokens=cache_read, input_includes_cache=input_includes_cache,
        source=SOURCE, scope=UsageScope.SESSION_COUNTER,
    )


def test_f001_snapshot_priority_still_advances_session_baseline() -> None:
    tracker = SessionUsageTracker()
    key = SessionCounterKey("s-f001", 1)
    t0 = UsageAccumulator(v2_enabled=True, session_key=key, session_tracker=tracker)
    assert t0.observe(_session_frame(100, 20)) is None

    t1 = UsageAccumulator(v2_enabled=True, session_key=key, session_tracker=tracker)
    snap = UsageUpdate(40, 9, source=SOURCE, scope=UsageScope.TURN_SNAPSHOT)
    expected_t1 = TurnUsage(40, 9, None, None, None, SOURCE)
    assert t1.observe(snap) == expected_t1
    assert t1.observe(_session_frame(140, 29)) == expected_t1
    assert t1.suppressed_session_frames == 1

    t2 = UsageAccumulator(v2_enabled=True, session_key=key, session_tracker=tracker)
    assert t2.observe(_session_frame(150, 31)) == TurnUsage(10, 2, None, None, None, SOURCE)
    assert t2.observe(_session_frame(165, 36)) == TurnUsage(25, 7, None, None, None, SOURCE)


def test_f002_f042_optional_counter_reset_and_new_optional_delta() -> None:
    tracker = SessionUsageTracker()
    reset_key = SessionCounterKey("s-reset", 1)
    assert tracker.observe_session_counter(reset_key, _session_frame(100, 20, cache_read=10)) == (
        None, "session_counter_without_baseline",
    )
    assert tracker.observe_session_counter(reset_key, _session_frame(100, 20, cache_read=2)) == (
        None, "session_counter_reset",
    )
    assert tracker.observe_session_counter(reset_key, _session_frame(110, 21, cache_read=5)) == (
        TurnUsage(10, 1, 3, None, None, SOURCE), None,
    )

    opt_key = SessionCounterKey("s-opt", 1)
    assert tracker.observe_session_counter(
        opt_key, _session_frame(100, 20, cache_read=None, input_includes_cache=False),
    ) == (None, "session_counter_without_baseline")
    assert tracker.observe_session_counter(
        opt_key, _session_frame(100, 20, cache_read=100, input_includes_cache=False),
    ) == (TurnUsage(100, 0, None, None, None, SOURCE), None)
    assert tracker.observe_session_counter(
        opt_key, _session_frame(100, 20, cache_read=110, input_includes_cache=False),
    ) == (TurnUsage(10, 0, 10, None, None, SOURCE), None)


def test_f003_session_tracker_semantics_flip_exact_prompt_delta() -> None:
    tracker = SessionUsageTracker()
    k1 = SessionCounterKey("s-flip-tf", 1)
    assert tracker.observe_session_counter(
        k1, _session_frame(100, 20, cache_read=30, input_includes_cache=True),
    ) == (None, "session_counter_without_baseline")
    assert tracker.observe_session_counter(
        k1, _session_frame(100, 20, cache_read=40, input_includes_cache=False),
    ) == (TurnUsage(40, 0, 10, None, None, SOURCE), None)

    k2 = SessionCounterKey("s-flip-ft", 1)
    assert tracker.observe_session_counter(
        k2, _session_frame(70, 20, cache_read=30, input_includes_cache=False),
    ) == (None, "session_counter_without_baseline")
    assert tracker.observe_session_counter(
        k2, _session_frame(140, 25, cache_read=40, input_includes_cache=True),
    ) == (TurnUsage(40, 5, 10, None, None, SOURCE), None)


def test_f044_invalid_frame_without_baseline_returns_invalid_reason() -> None:
    tracker = SessionUsageTracker()
    key = SessionCounterKey("s-invalid", 1)
    neg, boolean = _session_frame(-1, 5), _session_frame(True, 5)
    assert tracker.observe_session_counter(key, neg) == (None, "negative_counter")
    assert tracker.observe_session_counter(key, boolean) == (None, "invalid_counter_type")

    acc = UsageAccumulator(v2_enabled=True)
    assert acc.observe(neg) is None
    assert acc.missing_reason == "negative_counter"
    assert acc.observe(boolean) is None
    assert acc.missing_reason == "invalid_counter_type"


def test_f011_f054_egress_userinfo_stripping_preserves_route_format() -> None:
    raw = "http://user:secret@127.0.0.1:8080"
    route = "us:us-naive-quic@127.0.0.1:10871"
    usage = TurnUsage(1, 1, source=SOURCE)

    resolved_raw = resolve_agy_egress_proxy({}, explicit_proxy=raw)
    exported_raw = export_agy_usage_record_v2(usage, UsageExportContext(egress_proxy=raw))
    assert resolved_raw == "http://127.0.0.1:8080"
    assert exported_raw.egress_proxy == "http://127.0.0.1:8080"
    assert "secret" not in resolved_raw and "user" not in resolved_raw
    assert resolve_agy_egress_proxy({}, explicit_proxy=route) == route
    assert export_agy_usage_record_v2(usage, UsageExportContext(egress_proxy=route)).egress_proxy == route


def test_f012_f013_not_reached_overrides_usage_and_preserves_proxy_wire_source() -> None:
    usage = TurnUsage(10, 4, 0, None, None, "proxy_wire")
    not_reached = export_agy_usage_record_v2(usage, UsageExportContext(not_reached=True))
    assert not_reached.usage_state == "not_reached"
    assert not_reached.usage_present is False
    assert (
        not_reached.prompt_tokens, not_reached.completion_tokens, not_reached.cached_tokens,
        not_reached.cache_creation_tokens, not_reached.reasoning_tokens, not_reached.total_tokens,
    ) == (None, None, None, None, None, None)

    measured = export_agy_usage_record_v2(usage)
    assert measured.usage_state == "measured"
    assert measured.usage_present is True
    assert measured.source == "proxy_wire"


def test_f004_duplicate_expected_operation_marks_incomplete_and_missing() -> None:
    ops = [
        ExpectedOperation("cid-dup", "helium", "dsh", expected_hops=("client", "gateway")),
        ExpectedOperation("cid-dup", "helium", "dsh", expected_hops=("client", "gateway")),
    ]
    records = [
        HopRecord("cid-dup", "client", "observed", model="helium", client="dsh"),
        HopRecord("cid-dup", "gateway", "observed", model="helium", client="dsh"),
    ]
    joined = join_trace_hops(ops, records)
    assert len(joined) == 2
    for trace in joined:
        assert trace.complete is False
        assert trace.missing_hops == ("client", "gateway")
        assert all(hop.status == "missing" for hop in trace.hops.values())
    report = compute_coverage_report(joined)
    assert report.cells["helium:dsh"].covered_ops == 0
    assert report.cells["helium:dsh"].covered_pct == 0.0
    assert report.min_cell_pct == 0.0


def test_f005_not_reached_and_observed_conflicts_rejected_in_both_orders() -> None:
    declared = ExpectedOperation(
        "cid-nr", "helium", "dsh", expected_hops=("client", "upstream"),
        not_reached_hops=frozenset({"upstream"}),
    )
    recs_decl = [HopRecord("cid-nr", "client", "observed"), HopRecord("cid-nr", "upstream", "observed")]
    trace_decl = join_trace_hops([declared], recs_decl)[0]
    assert trace_decl.false_join_rejected == 1
    assert trace_decl.hops["upstream"].status == "not_reached"

    op = ExpectedOperation("cid-conf", "helium", "dsh", expected_hops=("client", "gateway"))
    client_rec = HopRecord("cid-conf", "client", "observed")
    obs = HopRecord("cid-conf", "gateway", "observed", start_ns=1, end_ns=2, dur_ms=0.001)
    nr = HopRecord("cid-conf", "gateway", "not_reached")
    for order in ([client_rec, obs, nr], [client_rec, nr, obs]):
        trace = join_trace_hops([op], order)[0]
        assert trace.false_join_rejected == 1
        assert trace.complete is False
        assert trace.hops["gateway"].status == "not_reached"
        assert trace.hops["gateway"].dur_ms is None
        assert compute_coverage_report([trace]).rejected_conflicts == 1


def test_f007_f008_exact_coverage_threshold_and_colon_cell_separation() -> None:
    assert meets_coverage_threshold(CellCoverage("x", 299, 296, 29600 / 299, 3, 0)) is False
    assert meets_coverage_threshold(CellCoverage("y", 100, 99, 99.0, 1, 0)) is True

    ops = [
        ExpectedOperation("cid-1", "a:b", "c", expected_hops=("client",)),
        ExpectedOperation("cid-2", "a", "b:c", expected_hops=("client",)),
    ]
    records = [HopRecord("cid-1", "client", "observed"), HopRecord("cid-2", "client", "observed")]
    report = compute_coverage_report(join_trace_hops(ops, records))
    assert len(report.cells) == 2
    assert set(report.cells.keys()) == {'["a:b","c"]', '["a","b:c"]'}


def test_f009_f050_f052_binder_lease_hop_and_ttl_validation() -> None:
    binder = GatewayTraceBinder(default_ttl_s=1.0, clock_ns=lambda: 0, env={})
    lease_a = binder.acquire("cid-same", "http://127.0.0.1:8080")
    lease_b = binder.acquire("cid-same", "http://127.0.0.1:8080")
    span_a = binder.start_gateway_span(lease_a.lease_id)
    assert span_a.lease_id == lease_a.lease_id
    with pytest.raises(LeaseError):
        binder.record_gateway_hop(lease_b.lease_id, span_a)

    wrong_hop = TraceSpan.start("cid-same", "upstream", clock_ns=lambda: 0)
    with pytest.raises(LeaseError):
        binder.record_gateway_hop(lease_a.lease_id, wrong_hop)
    with pytest.raises(LeaseError):
        binder.record_gateway_hop(lease_a.lease_id, wrong_hop, not_reached=True)
    from typing import cast

    for bad_ttl in (1e308, 1e-12, True, 0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(LeaseError):
            binder.acquire("cid-ttl", "http://127.0.0.1:8080", ttl_s=bad_ttl)
    with pytest.raises(LeaseError):
        binder.acquire("cid-ttl", "http://127.0.0.1:8080", ttl_s=cast(float, cast(object, "bad")))
    with pytest.raises(LeaseError):
        GatewayTraceBinder(env={"BRIDGE_AGY_TRACE_LEASE_TTL_S": "nan"})


def test_f023_future_annotations_is_line_one() -> None:
    root = Path(__file__).resolve().parents[2]
    for rel in ("core/agy_trace_v2.py", "adapters/agy_gateway_trace_v2.py"):
        assert (root / rel).read_text(encoding="utf-8").splitlines()[0] == "from __future__ import annotations"


def test_add_turn_usage_optional_fields_and_source_fallback() -> None:
    from core.turn_usage import TurnUsage
    from core.turn_usage_accumulator import _add_turn_usage

    prev = TurnUsage(10, 2, None, None, None, "agy_stream_json", None)
    delta = TurnUsage(5, 1, 3, None, None, "", 1.5)
    assert _add_turn_usage(prev, delta) == TurnUsage(15, 3, None, None, None, "agy_stream_json", None)

    rev = _add_turn_usage(
        TurnUsage(10, 2, 4, None, None, "agy_stream_json", 2.0),
        TurnUsage(5, 1, None, None, None, "", None),
    )
    assert rev == TurnUsage(15, 3, None, None, None, "agy_stream_json", None)

    both = _add_turn_usage(
        TurnUsage(10, 2, 4, None, None, "agy_stream_json", 2.0),
        TurnUsage(5, 1, 3, None, None, "agy_stream_json", 1.5),
    )
    assert both == TurnUsage(15, 3, 7, None, None, "agy_stream_json", 3.5)


def test_c3_egress_url_always_stripped_and_empty_source_preserved() -> None:
    assert resolve_agy_egress_proxy({}, explicit_proxy="http://proxy.local:8080/path?sig=secret#frag") == "http://proxy.local:8080"
    assert export_agy_usage_record_v2(None, UsageExportContext(source="")).source == ""


def test_c3_session_counter_raw_reset_and_non_comparable_flip() -> None:
    tracker = SessionUsageTracker()
    k_reset, k_flip = SessionCounterKey("s-c3-reset", 1), SessionCounterKey("s-c3-flip", 1)
    assert tracker.observe_session_counter(k_reset, _session_frame(100, 20, cache_read=10, input_includes_cache=False)) == (
        None, "session_counter_without_baseline",
    )
    assert tracker.observe_session_counter(k_reset, _session_frame(95, 20, cache_read=25, input_includes_cache=False)) == (
        None, "session_counter_reset",
    )
    assert tracker.observe_session_counter(k_flip, _session_frame(100, 20, cache_read=None, input_includes_cache=True)) == (
        None, "session_counter_without_baseline",
    )
    assert tracker.observe_session_counter(k_flip, _session_frame(100, 20, cache_read=40, input_includes_cache=False)) == (
        None, "session_counter_baseline_updated",
    )


def test_c3_trace_conflict_order_independent_unexpected_hop_and_false_join_count() -> None:
    from core.agy_trace_v2 import JoinedTrace

    op = ExpectedOperation("cid-c3", "helium", "dsh", expected_hops=("client", "gateway"), not_reached_hops=frozenset({"upstream"}))
    client_rec, gateway_rec = HopRecord("cid-c3", "client", "observed"), HopRecord("cid-c3", "gateway", "observed")
    unexp = join_trace_hops([op], [client_rec, gateway_rec, HopRecord("cid-c3", "upstream", "observed")])[0]
    assert unexp.complete is True
    assert unexp.false_join_rejected == 1
    nr = HopRecord("cid-c3", "gateway", "not_reached")
    for order in ([client_rec, gateway_rec, nr], [client_rec, nr, gateway_rec]):
        trace = join_trace_hops([op], order)[0]
        assert trace.false_join_rejected == 1
        assert trace.complete is False
    bad = JoinedTrace("cid-c3", "helium", "dsh", {"client": HopRecord("other", "client", "observed")}, False, ("gateway",), (), 0)
    assert compute_coverage_report([bad]).false_joins == 1


def test_c3_adapter_rejects_unbound_span_and_near_overflow_ttl() -> None:
    binder = GatewayTraceBinder(default_ttl_s=1.0, clock_ns=lambda: 0, env={})
    lease = binder.acquire("cid-ok", "http://127.0.0.1:8080").lease_id
    with pytest.raises(LeaseError):
        binder.record_gateway_hop(lease, TraceSpan.start("cid-ok", "gateway", clock_ns=lambda: 0))
    with pytest.raises(ValueError):
        binder.start_gateway_span(lease).bind_lease("other-lease")
    with pytest.raises(LeaseError):
        binder.acquire("cid-ovf", "http://127.0.0.1:8080", ttl_s=4_611_686_018.427388)
