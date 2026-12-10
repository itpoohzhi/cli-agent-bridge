"""Сквозной HTTP-шов Responses без сокетов и внешних зависимостей."""

from __future__ import annotations

import copy
import http.client
import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from adapters import ADAPTER_KINDS
from adapters.passthrough_adapter import PassthroughAdapter, ResponseSink
from core.backend_adapter import backend_entry_error
from core.passthrough_adapter_runtime import PassthroughRouteRefusal
from core.session_affinity import session_affinity
from tests.test_responses_sse_transcoder import EXPECTED_USAGE, USAGE, wire


class _Response:
    def __init__(self, body: bytes, *, sse: bool = True, status: int = 200) -> None:
        self.status = status
        self.will_close = True
        self._data = io.BytesIO(body)
        self._media = "text/event-stream" if sse else "application/json"
        self.headers = {"Content-Type": self._media, "Content-Length": str(len(body))}
        self.closed = False

    def getheader(self, name: str, default: Any = None) -> Any:
        return dict((key.lower(), value) for key, value in self.getheaders()).get(
            name.lower(), default
        )

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self.headers.items())

    def read(self, size: int = -1) -> bytes:
        return self._data.read(size)

    def readline(self, limit: int = -1) -> bytes:
        return self._data.readline(limit)

    def isclosed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


class _Sink(ResponseSink):
    def __init__(self, accepts: bool = False) -> None:
        self.status = 0
        self.chunks: list[bytes] = []
        self.headers: list[tuple[str, str]] = []
        self.accepts_presend_errors = accepts

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status = status
        self.headers = headers

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    @property
    def body(self) -> bytes:
        return b"".join(self.chunks)


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BRIDGE_CONNECTION_POOLING_ENABLED", "0")
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_STABLE_SESSION_AFFINITY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_SESSION_AFFINITY_SALT", "responses-test-private-salt")
    monkeypatch.setenv("BRIDGE_PASSTHROUGH_EARLY_FLUSH_ENABLED", "0")
    pending: list[_Response] = []
    sent: list[tuple[str, dict, dict]] = []

    class _Connection:
        sock = None

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.closed = False

        def connect(self) -> None:
            pass

        def request(
            self, method: str, path: str, *, body: bytes, headers: dict
        ) -> None:
            assert method == "POST"
            assert int(headers["Content-Length"]) == len(body)
            sent.append((path, json.loads(body), headers))

        def getresponse(self) -> _Response:
            return pending.pop(0)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(http.client, "HTTPConnection", _Connection)
    adapter = PassthroughAdapter(
        "opencode-go-subq",
        {
            "kind": "passthrough",
            "base_url": "http://127.0.0.1:10830/go/v1",
            "options": {"upstream_api": "responses"},
            "per_request_headers": {"x-opencode-session": "{session_affinity}"},
            "failover_statuses": [402, 403],
        },
        lambda: {},
    )
    try:
        yield adapter, pending, sent
    finally:
        adapter.shutdown()


def _call(adapter: PassthroughAdapter, body: dict, sink: _Sink | None = None) -> _Sink:
    sink = sink or _Sink()
    original = copy.deepcopy(body)
    adapter.handle(
        path="/v1/chat/completions?test=1",
        request=body,
        raw_body=json.dumps(body).encode(),
        headers={},
        sink=sink,
    )
    assert body == original
    return sink


@pytest.mark.parametrize("stream", [False, True])
def test_http_tool_history_affinity_and_usage(transport, stream: bool) -> None:
    adapter, pending, sent = transport
    body = {
        "model": "m",
        "stream": stream,
        "messages": [
            {"role": "user", "content": "calculate"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_a",
                        "type": "function",
                        "function": {"name": "f", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_a", "content": "42"},
        ],
    }
    response = _Response(
        wire(
            [
                {
                    "type": "response.created",
                    "response": {"id": "resp_1", "created_at": 1, "model": "m"},
                },
                {"type": "response.output_text.delta", "delta": "answer: 42"},
                {"type": "response.completed", "response": {"usage": USAGE}},
            ]
        )
    )
    pending.append(response)
    sink = _call(adapter, body)
    assert sink.status == 200
    path, outbound, headers = sent[0]
    assert path == "/go/v1/responses?test=1"
    assert outbound["store"] is False and outbound["stream"] is True
    assert "stream_options" not in outbound and "messages" not in outbound
    assert outbound["input"][-1] == {
        "type": "function_call_output",
        "call_id": "call_a",
        "output": "42",
    }
    assert headers["x-opencode-session"] == session_affinity(
        json.dumps(outbound).encode(), {}, adapter.id
    )
    if stream:
        assert b"answer: 42" in sink.body and b"[DONE]" in sink.body
    else:
        doc = json.loads(sink.body)
        assert doc["choices"][0]["message"]["content"] == "answer: 42"
        assert doc["usage"] == EXPECTED_USAGE
    assert response.closed


def test_direct_json_and_tool_policy(
    transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, pending, sent = transport
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "0")
    doc = {
        "id": "resp_1",
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}
        ],
        "usage": USAGE,
    }
    pending.append(_Response(json.dumps(doc).encode(), sse=False))
    sink = _call(adapter, {"model": "m", "messages": [], "tool_choice": "none"})
    result = json.loads(sink.body)
    assert result["model"] == "m" and result["choices"][0]["message"]["content"] == "ok"
    assert sent[-1][1]["stream"] is False and sent[-1][1]["tool_choice"] == "none"
    doc["output"] = [
        {"type": "function_call", "call_id": "a", "name": "f", "arguments": "{}"}
    ]
    pending.append(_Response(json.dumps(doc).encode(), sse=False))
    sink = _call(adapter, {"messages": [], "tool_choice": "none"})
    assert sink.status == 502
    assert json.loads(sink.body)["error"]["type"] == "upstream_tool_mode_violation"


@pytest.mark.parametrize("status", [400, 402, 403, 500])
def test_errors_are_preserved_and_failover_survives(transport, status: int) -> None:
    adapter, pending, _ = transport
    body = b'{"error":{"message":"subscription credit exhausted","type":"permission_error"}}'
    pending.append(_Response(body, sse=False, status=status))
    if status in (402, 403):
        with pytest.raises(PassthroughRouteRefusal) as caught:
            _call(adapter, {"messages": []}, _Sink(accepts=True))
        assert caught.value.status_code == status and caught.value.response_body == body
    else:
        sink = _call(adapter, {"messages": []})
        assert sink.status == status and sink.body == body


def test_invalid_request_never_opens_connection(transport) -> None:
    adapter, _, sent = transport
    sink = _call(adapter, {"messages": "invalid"})
    assert sink.status == 400 and not sent
    assert json.loads(sink.body)["error"]["type"] == "invalid_request_error"


def test_options_schema_and_catalog_are_isolated() -> None:
    root = Path(__file__).resolve().parents[1]
    fleet = json.loads((root / "fleet.json").read_text())
    assert fleet["backends"]["opencode-go-subq"]["options"] == {
        "upstream_api": "responses"
    }
    baseline = json.loads(
        subprocess.check_output(["git", "show", "HEAD:fleet.json"], cwd=root)
    )
    for key, backend in baseline["backends"].items():
        if key != "opencode-go-subq":
            assert fleet["backends"][key] == backend
    entry = copy.deepcopy(fleet["backends"]["opencode-go-subq"])
    assert backend_entry_error("opencode-go-subq", entry, ADAPTER_KINDS) == ""
    entry["options"]["upstream_api"] = "bogus"
    assert (
        backend_entry_error(
            "opencode-go-subq", entry, ADAPTER_KINDS, constraints_enabled=True
        )
        == "backend_upstream_api_invalid"
    )
    assert (
        backend_entry_error("opencode-go-subq", entry, ADAPTER_KINDS)
        == "backend_upstream_api_invalid"
    )
