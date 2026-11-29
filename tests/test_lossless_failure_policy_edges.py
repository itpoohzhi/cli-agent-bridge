"""Edge cases for core.lossless_failure_policy: reason priority, facts extraction."""

from __future__ import annotations

import dataclasses

import pytest
from lossless_failure_helpers import (
    LEGACY_ERR,
    REQ_ID,
    FakeResult,
    classify,
    facts_of,
    out_of,
    receipt,
)

from core import lossless_failure_policy as fp

# ---- pick_primary_reason ---------------------------------------------------


def test_pick_specific_with_seq_beats_general_and_generic() -> None:
    got = fp.pick_primary_reason(
        ("RuntimeError", None), ("ack_phase_timeout", 3), ("chunk_ack_timeout", 2)
    )
    assert got == ("chunk_ack_timeout", 2)


def test_pick_specific_with_seq_beats_specific_without_seq() -> None:
    got = fp.pick_primary_reason(("stdin_write_failed", None), ("chunk_ack_eof", 4))
    assert got == ("chunk_ack_eof", 4)


def test_pick_specific_without_seq_beats_general() -> None:
    got = fp.pick_primary_reason(("ack_phase_timeout", 5), ("ack_reader_stuck", None))
    assert got == ("ack_reader_stuck", None)


def test_pick_general_preserves_seq_and_beats_other() -> None:
    got = fp.pick_primary_reason(("ValueError", 1), ("ack_phase_timeout", 7))
    assert got == ("ack_phase_timeout", 7)


def test_pick_other_reason_used_when_alone() -> None:
    assert fp.pick_primary_reason((None, 1), ("", None), ("OSError", None)) == (
        "OSError",
        None,
    )


def test_pick_empty_returns_blank() -> None:
    assert fp.pick_primary_reason() == ("", None)
    assert fp.pick_primary_reason((None, None), ("", 3)) == ("", None)


# ---- facts / wire ----------------------------------------------------------


def test_wire_dict_is_exact_allow_list() -> None:
    facts = facts_of(idle_window_s=12.0, sliding_resets=4, response_started=False)
    assert facts.to_wire_dict() == {
        "reason": "chunk_ack_timeout",
        "seq": 1,
        "chunks_delivered": 1,
        "had_progress": False,
        "out_bytes": 0,
        "pre_commit": True,
        "phase": "A",
    }


def test_facts_are_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        facts_of().reason = "x"  # type: ignore[misc]


def test_extract_from_lossless_failure_matches_w0_contract() -> None:
    facts = fp.extract_lossless_failure_facts(out_of())
    assert facts is not None
    assert facts.to_wire_dict() == {
        "reason": "chunk_ack_timeout",
        "seq": 1,
        "chunks_delivered": 1,
        "had_progress": False,
        "out_bytes": 0,
        "pre_commit": True,
        "phase": "A",
    }
    assert (facts.sliding_resets, facts.idle_window_s) == (0, None)


def test_extract_returns_none_for_legacy_failure() -> None:
    legacy = {
        "state": "agy_error",
        "err": LEGACY_ERR,
        "request_id": "req_056b6b78df62b8eb",
        "out_bytes": 0,
        "response_started": False,
    }
    assert fp.extract_lossless_failure_facts(legacy) is None
    assert fp.extract_lossless_failure_facts({"lossless_failure": {}}) is None
    assert fp.extract_lossless_failure_facts({"lossless_failure": "oops"}) is None


def test_extract_from_result_andreceipt() -> None:
    res = FakeResult(
        ok=False,
        reason="chunk_ack_timeout",
        chunks_delivered=2,
        receipt=receipt(index=2),
        had_progress=True,
        idle_window_s=30.0,
        sliding_resets=3,
    )
    facts = fp.extract_lossless_failure_facts({"out_bytes": 0}, result=res)
    assert facts is not None
    assert (facts.reason, facts.seq, facts.chunks_delivered) == (
        "chunk_ack_timeout",
        2,
        2,
    )
    assert (facts.had_progress, facts.idle_window_s, facts.sliding_resets) == (
        True,
        30.0,
        3,
    )
    assert (facts.phase, facts.pre_commit) == ("A", True)


def test_receipt_chunk_index_zero_preserves_seq_zero() -> None:
    res = FakeResult(
        ok=False,
        reason="chunk_ack_timeout",
        chunks_delivered=0,
        receipt=receipt(index=0),
    )
    facts = fp.extract_lossless_failure_facts({"out_bytes": 0}, result=res)
    assert facts is not None and facts.seq == 0
    err, wire = classify(facts, raw_error=LEGACY_ERR, request_id=REQ_ID)
    assert "seq=0" in err.message
    assert wire is not None and wire["seq"] == 0


def test_receipt_seq_none_when_absent_or_invalid() -> None:
    absent = FakeResult(ok=False, reason="chunk_ack_timeout", chunks_delivered=0)
    facts = fp.extract_lossless_failure_facts({"out_bytes": 0}, result=absent)
    assert facts is not None and facts.seq is None
    for bad in (None, -1, True, "0"):
        rc = receipt(index=1)
        object.__setattr__(rc, "chunk_index", bad)
        res = FakeResult(
            ok=False, reason="chunk_ack_timeout", chunks_delivered=0, receipt=rc
        )
        facts = fp.extract_lossless_failure_facts({"out_bytes": 0}, result=res)
        assert facts is not None and facts.seq is None


def test_extract_ignores_successful_result() -> None:
    res = FakeResult(
        ok=True, reason="chunk_ack_timeout", chunks_delivered=1, receipt=receipt()
    )
    assert fp.extract_lossless_failure_facts({"out_bytes": 0}, result=res) is None


def test_extract_prefers_specific_over_general_across_sources() -> None:
    res = FakeResult(
        ok=False,
        reason="ack_phase_timeout",
        chunks_delivered=1,
        receipt=receipt("ack_phase_timeout", 1),
    )
    out = out_of()
    facts = fp.extract_lossless_failure_facts(out, result=res)
    assert facts is not None
    assert (facts.reason, facts.seq) == ("chunk_ack_timeout", 1)


def test_extract_had_progress_precedence() -> None:
    res = FakeResult(
        ok=False, reason="chunk_ack_timeout", chunks_delivered=1, had_progress=True
    )
    out = out_of(had_progress=True)
    out["lossless_failure"] = {
        "reason": "chunk_ack_timeout",
        "seq": 1,
        "had_progress": False,
    }
    facts = fp.extract_lossless_failure_facts(out, result=res)
    assert facts is not None and facts.had_progress is False
    del out["lossless_failure"]["had_progress"]  # type: ignore[attr-defined]
    facts = fp.extract_lossless_failure_facts(out, result=res)
    assert facts is not None and facts.had_progress is True
    facts = fp.extract_lossless_failure_facts(out)
    assert facts is not None and facts.had_progress is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"out_bytes": 10},
        {"response_started": True},
    ],
)
def test_extract_post_progress_is_not_pre_commit(overrides: dict[str, object]) -> None:
    facts = fp.extract_lossless_failure_facts(out_of(**overrides))
    assert facts is not None and facts.pre_commit is False


def test_extract_non_a_phase_or_unknown_reason_not_pre_commit() -> None:
    out = out_of()
    out["lossless_failure"] = {"reason": "chunk_ack_timeout", "seq": 1, "phase": "B"}
    facts = fp.extract_lossless_failure_facts(out)
    assert facts is not None and (facts.phase, facts.pre_commit) == ("B", False)
    out["lossless_failure"] = {"reason": "RuntimeError"}
    facts = fp.extract_lossless_failure_facts(out)
    assert facts is not None and (facts.phase, facts.pre_commit) == ("", False)


def test_extract_sanitizes_bad_numbers() -> None:
    out = out_of(out_bytes=-5)
    out["lossless_failure"] = {
        "reason": "chunk_ack_timeout",
        "seq": True,
        "chunks_delivered": -1,
        "idle_window_s": float("nan"),
        "sliding_resets": "x",
    }
    facts = fp.extract_lossless_failure_facts(out)
    assert facts is not None
    assert (facts.seq, facts.chunks_delivered, facts.out_bytes) == (None, 0, 0)
    assert (facts.idle_window_s, facts.sliding_resets) == (None, 0)
