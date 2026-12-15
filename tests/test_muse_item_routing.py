"""Regression tests for Muse reasoning summary and commentary routing."""

from __future__ import annotations

from dataclasses import replace
import json

from adapters.stdio_drivers.muse_codec import decode_msp_line
from adapters.stdio_drivers.muse_driver import MuseMspDriver
from core.stdio_resident.muse_item_routing import MAX_TRACKED_ITEMS, MuseItemRouter
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.turn_stream import TurnStreamAssembler

_SID = "01a235b9-4d18-7501-a226-e7bb1ba8a58e"
_TID = "01a235b9-4d43-7ab6-8ab2-c270028fda3a"
_SUMMARY = (
    "Evaluating release readiness evidence against criteria and structuring "
    "a JSON-only response with issues, defects, and verdict."
)
_FINAL_JSON = (
    '{"issues": [{"description": "Restart claim unsupported; evidence shows '
    'only GET /health 200 OK.", "hallucination": false, "severity": '
    '"BLOCKING_EVIDENCE"}, {"description": "Release readiness inferred from '
    'health alone; other criteria unverified.", "hallucination": false, '
    '"severity": "BLOCKING_EVIDENCE"}], "defects": 2, "verdict": "ISSUES"}'
)

_CASE1_WIRE_FRAMES: tuple[str, ...] = (
    json.dumps({
        "jsonrpc": "2.0",
        "method": "turn/modelAttemptStarted",
        "params": {"sessionId": _SID, "turnId": _TID},
    }),
    json.dumps({
        "jsonrpc": "2.0",
        "method": "item/started",
        "params": {
            "sessionId": _SID,
            "item": {
                "itemId": "c6b33300-9834-4baf-8ce4-93f48bb9d2f5",
                "kind": "reasoning",
                "turnId": _TID,
                "revision": 1,
                "status": "inProgress",
                "summary": [""],
            },
        },
    }),
    json.dumps({
        "jsonrpc": "2.0",
        "method": "item/delta",
        "params": {
            "sessionId": _SID,
            "itemId": "c6b33300-9834-4baf-8ce4-93f48bb9d2f5",
            "field": "summary.0",
            "delta": _SUMMARY,
        },
    }),
    json.dumps({
        "jsonrpc": "2.0",
        "method": "item/completed",
        "params": {
            "sessionId": _SID,
            "item": {
                "itemId": "c6b33300-9834-4baf-8ce4-93f48bb9d2f5",
                "kind": "reasoning",
                "turnId": _TID,
                "revision": 2,
                "status": "completed",
                "summary": [_SUMMARY],
            },
        },
    }),
    json.dumps({
        "jsonrpc": "2.0",
        "method": "item/started",
        "params": {
            "sessionId": _SID,
            "item": {
                "itemId": "792313b0-0240-4c80-9260-5b67d36de009",
                "kind": "agentMessage",
                "turnId": _TID,
                "revision": 1,
                "status": "inProgress",
                "text": "",
                "messagePhase": "finalAnswer",
            },
        },
    }),
    json.dumps({"jsonrpc": "2.0", "method": "item/delta", "params": {"sessionId": _SID, "itemId": "792313b0-0240-4c80-9260-5b67d36de009", "field": "text", "delta": '{"issues": [{"description": "Restart'}}),
    json.dumps({"jsonrpc": "2.0", "method": "item/delta", "params": {"sessionId": _SID, "itemId": "792313b0-0240-4c80-9260-5b67d36de009", "field": "text", "delta": ' claim unsupported; evidence shows only GET /health 200 OK.", "halluc'}}),
    json.dumps({"jsonrpc": "2.0", "method": "item/delta", "params": {"sessionId": _SID, "itemId": "792313b0-0240-4c80-9260-5b67d36de009", "field": "text", "delta": 'ination": false, "severity": "BLOCKING_EVIDENCE"}, {"description'}}),
    json.dumps({"jsonrpc": "2.0", "method": "item/delta", "params": {"sessionId": _SID, "itemId": "792313b0-0240-4c80-9260-5b67d36de009", "field": "text", "delta": '": "Release readiness inferred from health alone; other criteria unverified.", "hall'}}),
    json.dumps({"jsonrpc": "2.0", "method": "item/delta", "params": {"sessionId": _SID, "itemId": "792313b0-0240-4c80-9260-5b67d36de009", "field": "text", "delta": 'ucination": false, "severity": "BLOCKING_EVIDENCE"}], "'}}),
    json.dumps({"jsonrpc": "2.0", "method": "item/delta", "params": {"sessionId": _SID, "itemId": "792313b0-0240-4c80-9260-5b67d36de009", "field": "text", "delta": 'defects": 2, "verdict": "ISSUES"}'}}),
    json.dumps({
        "jsonrpc": "2.0",
        "method": "item/completed",
        "params": {
            "sessionId": _SID,
            "item": {
                "itemId": "792313b0-0240-4c80-9260-5b67d36de009",
                "kind": "agentMessage",
                "turnId": _TID,
                "revision": 2,
                "status": "completed",
                "text": _FINAL_JSON,
                "messagePhase": "finalAnswer",
            },
        },
    }),
    json.dumps({"jsonrpc": "2.0", "method": "turn/completed", "params": {"sessionId": _SID, "turnId": _TID}}),
)


def test_case1_wire_replay_separates_reasoning_summary_from_final_json() -> None:
    drv = MuseMspDriver()
    assembler = TurnStreamAssembler()
    content_parts: list[str] = []
    reasoning_parts: list[str] = []

    for line in _CASE1_WIRE_FRAMES:
        chunk = drv.decode_line(line)
        assert chunk is not None
        delta = assembler.process_chunk(chunk)
        if delta.content:
            content_parts.append(delta.content)
        if delta.reasoning_content:
            reasoning_parts.append(delta.reasoning_content)

    full_content = "".join(content_parts)
    full_reasoning = "".join(reasoning_parts)

    assert full_content == _FINAL_JSON
    assert "\n\n" not in full_content
    assert json.loads(full_content)["verdict"] == "ISSUES"
    assert full_reasoning == _SUMMARY
    assert _SID not in drv._streamed_items


def test_commentary_phase_routes_to_reasoning_and_final_answer_to_content() -> None:
    drv = MuseMspDriver()
    assembler = TurnStreamAssembler()
    lines = (
        json.dumps({
            "jsonrpc": "2.0",
            "method": "item/started",
            "params": {"sessionId": _SID, "item": {"itemId": "comm-1", "kind": "agentMessage", "messagePhase": "commentary"}},
        }),
        json.dumps({
            "jsonrpc": "2.0",
            "method": "item/delta",
            "params": {"sessionId": _SID, "itemId": "comm-1", "field": "text", "delta": "Checking files."},
        }),
        json.dumps({
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {"sessionId": _SID, "item": {"itemId": "comm-1", "kind": "agentMessage", "text": "Checking files.", "messagePhase": "commentary"}},
        }),
        json.dumps({
            "jsonrpc": "2.0",
            "method": "item/started",
            "params": {"sessionId": _SID, "item": {"itemId": "ans-1", "kind": "agentMessage", "messagePhase": "finalAnswer"}},
        }),
        json.dumps({
            "jsonrpc": "2.0",
            "method": "item/delta",
            "params": {"sessionId": _SID, "itemId": "ans-1", "field": "text", "delta": '{"ok": true}'},
        }),
        json.dumps({
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {"sessionId": _SID},
        }),
    )
    content, reasoning = "", ""
    for line in lines:
        chunk = drv.decode_line(line)
        assert chunk is not None
        delta = assembler.process_chunk(chunk)
        content += delta.content
        reasoning += delta.reasoning_content

    assert content == '{"ok": true}'
    assert reasoning == "Checking files."
    assert _SID not in drv._streamed_items


def test_stateless_decode_msp_line_routes_summary_and_commentary() -> None:
    delta_chunk = decode_msp_line(json.dumps({
        "jsonrpc": "2.0",
        "method": "item/delta",
        "params": {"itemId": "r1", "field": "summary.0", "delta": "Step 1"},
    }))
    assert delta_chunk.text == ""
    assert delta_chunk.reasoning == "Step 1"

    completed_reasoning = decode_msp_line(json.dumps({
        "jsonrpc": "2.0",
        "method": "item/completed",
        "params": {"item": {"itemId": "r1", "kind": "reasoning", "summary": ["a", "", "b"]}},
    }))
    assert completed_reasoning.text == ""
    assert completed_reasoning.reasoning == "a\n\nb"

    completed_commentary = decode_msp_line(json.dumps({
        "jsonrpc": "2.0",
        "method": "item/completed",
        "params": {"item": {"itemId": "c1", "kind": "agentMessage", "text": "Thinking", "messagePhase": "commentary"}},
    }))
    assert completed_commentary.text == ""
    assert completed_commentary.reasoning == "Thinking"


def test_router_bounds_tracked_items_and_isolates_sessions() -> None:
    assert MAX_TRACKED_ITEMS == 1024
    router = MuseItemRouter(max_tracked_items=2)

    for idx in range(3):
        router.route_chunk(
            DecodedChunk(),
            "sid1",
            "item/started",
            {"item": {"itemId": f"item-{idx}", "kind": "reasoning"}},
        )
    router.route_chunk(
        DecodedChunk(),
        "sid2",
        "item/started",
        {"item": {"itemId": "item-0", "kind": "agentMessage", "messagePhase": "finalAnswer"}},
    )

    evicted = router.route_chunk(
        DecodedChunk(text="not-tracked"),
        "sid1",
        "item/delta",
        {"itemId": "item-0", "field": "text"},
    )
    assert evicted.text == "not-tracked"
    assert evicted.reasoning == ""

    retained = router.route_chunk(
        DecodedChunk(text="still-tracked"),
        "sid1",
        "item/delta",
        {"itemId": "item-2", "field": "text"},
    )
    assert retained.text == ""
    assert retained.reasoning == "still-tracked"

    router.clear_session("sid1")
    after_clear_sid2 = router.route_chunk(
        DecodedChunk(text="sid2-text"),
        "sid2",
        "item/delta",
        {"itemId": "item-0", "field": "text"},
    )
    assert after_clear_sid2.text == "sid2-text"
    assert after_clear_sid2.reasoning == ""


def test_same_item_completed_continuation_does_not_insert_separator() -> None:
    """Recovered suffix on item/completed for the same itemId appends exact bytes without \n\n."""
    drv = MuseMspDriver()
    assembler = TurnStreamAssembler()
    item_id = "item-recovered-1"
    comm_id = "comm-recovered-1"
    prefix_a = "ROW-1092: ok\n"
    prefix_b = "ROW-1093: alp"
    suffix = "ha-bravo\nROW-1094: done"
    comm_prefix = "Checking alp"
    comm_suffix = "ha-bravo"

    pre_lines = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "item/started",
                "params": {
                    "sessionId": _SID,
                    "item": {
                        "itemId": comm_id,
                        "kind": "agentMessage",
                        "messagePhase": "commentary",
                    },
                },
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "item/delta",
                "params": {
                    "sessionId": _SID,
                    "itemId": comm_id,
                    "field": "text",
                    "delta": comm_prefix,
                },
            }
        ),
    )
    comm_completed_line = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {
                "sessionId": _SID,
                "item": {
                    "itemId": comm_id,
                    "kind": "agentMessage",
                    "text": comm_prefix,
                    "messagePhase": "commentary",
                    "truncated": True,
                    "outputRef": {"id": "out-comm-1"},
                },
            },
        }
    )
    content_pre_lines = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "item/started",
                "params": {
                    "sessionId": _SID,
                    "item": {
                        "itemId": item_id,
                        "kind": "agentMessage",
                        "messagePhase": "finalAnswer",
                    },
                },
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "item/delta",
                "params": {
                    "sessionId": _SID,
                    "itemId": item_id,
                    "field": "text",
                    "delta": prefix_a,
                },
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "item/delta",
                "params": {
                    "sessionId": _SID,
                    "itemId": item_id,
                    "field": "text",
                    "delta": prefix_b,
                },
            }
        ),
    )
    content_completed_line = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {
                "sessionId": _SID,
                "item": {
                    "itemId": item_id,
                    "kind": "agentMessage",
                    "text": prefix_a + prefix_b,
                    "messagePhase": "finalAnswer",
                    "truncated": True,
                    "outputRef": {"id": "out-ans-1"},
                },
            },
        }
    )

    content = ""
    reasoning = ""
    for line in pre_lines:
        chunk = drv.decode_line(line)
        assert chunk is not None
        delta = assembler.process_chunk(chunk)
        content += delta.content
        reasoning += delta.reasoning_content

    comm_completed = drv.decode_line(comm_completed_line)
    assert comm_completed is not None
    assert comm_completed.reasoning == ""
    delta = assembler.process_chunk(replace(comm_completed, reasoning=comm_suffix))
    content += delta.content
    reasoning += delta.reasoning_content

    for line in content_pre_lines:
        chunk = drv.decode_line(line)
        assert chunk is not None
        delta = assembler.process_chunk(chunk)
        content += delta.content
        reasoning += delta.reasoning_content

    content_completed = drv.decode_line(content_completed_line)
    assert content_completed is not None
    assert content_completed.text == ""
    delta = assembler.process_chunk(replace(content_completed, text=suffix))
    content += delta.content
    reasoning += delta.reasoning_content

    assert content == prefix_a + prefix_b + suffix
    assert "alp\n\nha-bravo" not in content
    assert reasoning == comm_prefix + comm_suffix
    assert "alp\n\nha-bravo" not in reasoning


def test_distinct_or_unidentified_item_completed_still_separates() -> None:
    """Distinct itemIds and missing itemIds on item/completed preserve \n\n separation."""
    drv = MuseMspDriver()
    assembler = TurnStreamAssembler()

    def _feed(line: str, *, override_text: str | None = None) -> str:
        chunk = drv.decode_line(line)
        assert chunk is not None
        if override_text is not None:
            chunk = replace(chunk, text=override_text)
        return assembler.process_chunk(chunk).content

    parts: list[str] = [
        _feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "item/delta",
                    "params": {
                        "sessionId": _SID,
                        "itemId": "item-a",
                        "field": "text",
                        "delta": "First block.",
                    },
                }
            )
        ),
        _feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {
                        "sessionId": _SID,
                        "item": {
                            "itemId": "item-a",
                            "kind": "agentMessage",
                            "text": "First block.",
                            "truncated": True,
                            "outputRef": {"id": "out-a"},
                        },
                    },
                }
            ),
            override_text=" Continued.",
        ),
        _feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {
                        "sessionId": _SID,
                        "item": {
                            "itemId": "item-b",
                            "kind": "agentMessage",
                            "text": "Second block.",
                        },
                    },
                }
            )
        ),
        _feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "item/delta",
                    "params": {
                        "sessionId": _SID,
                        "itemId": "item-c",
                        "field": "text",
                        "delta": "Third block.",
                    },
                }
            )
        ),
        _feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {
                        "sessionId": _SID,
                        "item": {
                            "itemId": "item-d",
                            "kind": "agentMessage",
                            "text": "Fourth block.",
                        },
                    },
                }
            )
        ),
        _feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "item/delta",
                    "params": {
                        "sessionId": _SID,
                        "itemId": "item-e",
                        "field": "text",
                        "delta": "Fifth block.",
                    },
                }
            )
        ),
        _feed(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {
                        "sessionId": _SID,
                        "item": {"kind": "agentMessage", "text": "Sixth block."},
                    },
                }
            )
        ),
    ]
    assert "".join(parts) == (
        "First block. Continued.\n\nSecond block.\n\nThird block."
        "\n\nFourth block.\n\nFifth block.\n\nSixth block."
    )
