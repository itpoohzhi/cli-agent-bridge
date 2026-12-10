"""HTTP-регрессии Responses: ошибки, финальное тело, заголовки."""

from __future__ import annotations

import gzip
import json
from typing import Any

import pytest

from core.session_affinity import session_affinity
from tests.test_passthrough_responses_compat import (
    _Response,
    _call,
    transport as transport,
)
from tests.test_responses_rework_contract import MALFORMED_EVENTS
from tests.test_responses_sse_transcoder import wire


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "failed", "error": {"message": "boom"}},
        {"status": "error", "error": {"message": "boom"}},
        {"status": "completed", "error": {"message": "boom"}},
    ],
)
def test_failed_json_is_http_502(transport, monkeypatch, fields: dict) -> None:
    adapter, pending, _ = transport
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "0")
    response = _Response(json.dumps({**fields, "output": []}).encode(), sse=False)
    pending.append(response)
    sink = _call(adapter, {"messages": []})
    assert sink.status == 502
    error = json.loads(sink.body)["error"]
    assert error["type"] == "upstream_invalid_response"
    assert error["message"] == "boom"
    assert response.closed


@pytest.mark.parametrize("event", MALFORMED_EVENTS[:-2])
def test_malformed_sse_is_terminal_http_error(transport, event: dict) -> None:
    adapter, pending, _ = transport
    response = _Response(wire([event, {"type": "response.completed"}]))
    pending.append(response)
    sink = _call(adapter, {"messages": [], "stream": True})
    assert sink.status == 200
    chunks = [
        json.loads(line[6:])
        for line in sink.body.splitlines()
        if line.startswith(b"data: {")
    ]
    assert chunks[-1]["error"]["code"] == "upstream_invalid_response"
    assert sink.body.count(b"data: [DONE]") == 1
    assert response.closed


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate"])
def test_encoded_nonstream_is_rejected(transport, monkeypatch, encoding: str) -> None:
    adapter, pending, _ = transport
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "0")
    body = b'{"output": []}'
    response = _Response(gzip.compress(body) if encoding == "gzip" else body, sse=False)
    response.headers["Content-Encoding"] = encoding
    pending.append(response)
    sink = _call(adapter, {"messages": []})
    assert sink.status == 502
    assert json.loads(sink.body)["error"]["type"] == "upstream_invalid_response"
    assert b"Content-Encoding" in sink.body


@pytest.mark.parametrize(
    "media", ["text/plain", "text/html", "", "application/notjson"]
)
def test_non_json_nonstream_is_rejected(transport, monkeypatch, media: str) -> None:
    adapter, pending, _ = transport
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "0")
    response = _Response(b'{"output": []}', sse=False)
    response.headers["Content-Type"] = media
    pending.append(response)
    sink = _call(adapter, {"messages": []})
    assert sink.status == 502
    assert json.loads(sink.body)["error"]["type"] == "upstream_invalid_response"
    assert b"Content-Type" in sink.body


@pytest.mark.parametrize("media", ["application/json", "application/vnd.test+json"])
def test_transcoded_body_has_its_own_content_length(
    transport, monkeypatch, media: str
) -> None:
    adapter, pending, _ = transport
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "0")
    body = b'{"output": []}'
    response = _Response(body, sse=False)
    response.headers["Content-Type"] = media + "; charset=utf-8"
    response.headers["Content-Encoding"] = "identity"
    pending.append(response)
    sink = _call(adapter, {"messages": []})
    assert sink.status == 200 and len(sink.body) != len(body)
    assert json.loads(sink.body)["object"] == "chat.completion"
    assert [v for k, v in sink.headers if k.lower() == "content-length"] == [
        str(len(sink.body))
    ]


def test_affinity_uses_final_wire_body_and_stays_stable(transport) -> None:
    adapter, pending, sent = transport
    body: dict[str, Any] = {
        "stream": True,
        "messages": [
            {"role": "system", "content": "instructions"},
            {"role": "user", "content": "first 😀"},
        ],
    }
    for turn in range(2):
        if turn:
            body["messages"].extend(
                [
                    {"role": "assistant", "content": "answer"},
                    {"role": "user", "content": "continue"},
                ]
            )
        pending.append(_Response(wire([{"type": "response.completed"}])))
        assert _call(adapter, body).status == 200
        _, outbound, headers = sent[-1]
        expected = session_affinity(json.dumps(outbound).encode(), {}, adapter.id)
        assert headers["x-opencode-session"] == expected
        assert headers["x-opencode-session"] != session_affinity(
            json.dumps(body).encode(), {}, adapter.id
        )
    assert sent[0][2]["x-opencode-session"] == sent[1][2]["x-opencode-session"]


@pytest.mark.parametrize("fields", [{"stop": "END"}, {"n": 2}, {"seed": 42}])
def test_unsupported_controls_are_http_400_without_upstream(
    transport, fields: dict
) -> None:
    adapter, _, sent = transport
    sink = _call(adapter, {"messages": [], **fields})
    assert sink.status == 400 and not sent
    assert json.loads(sink.body)["error"]["type"] == "invalid_request_error"
