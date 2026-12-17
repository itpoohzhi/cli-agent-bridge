"""AC 1–8: premature length, delivery timing, retries and restartless kill-switch."""
from __future__ import annotations

import json
import random
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest

from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from adapters.gigachat_gopro_openai_adapter import GigaChatGoProOpenAIAdapter
from core import gopro_shared, runtime_env
from core.gopro_errors import upstream_premature_length
from core.gopro_premature_length import PrematureLengthGuard, run_guarded_exchange
from core.gopro_limits import load_gopro_limits
from core.gopro_transport import GoProTransport
from core.passthrough_adapter_runtime import PassthroughRouteRefusal

FLAG = "BRIDGE_GOPRO_PREMATURE_LENGTH_GUARD_ENABLED"
ROOT = Path(__file__).resolve().parents[2]


def frame(payload: Mapping[str, object]) -> bytes:
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode()


def response(delta: Mapping[str, object], finish: str = "length", tokens: object = 1) -> list[bytes]:
    return [frame({"choices": [{"index": 0, "delta": delta}]}),
            frame({"choices": [{"index": 0, "delta": dict[str, object](), "finish_reason": finish}]}),
            frame({"choices": [], "usage": {"prompt_tokens": 35848, "completion_tokens": tokens}}),
            b"data: [DONE]\n\n"]


class Sink:
    def __init__(self) -> None:
        self.accepts_presend_errors: bool = False
        self.starts: list[int] = []
        self.body: bytearray = bytearray()
        self.gone: bool = False
        self.usages: list[Mapping[str, object]] = []
        self._handler: Sink = self

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        del headers
        self.starts.append(status)

    def write(self, data: bytes) -> None:
        self.body.extend(data)

    def client_gone(self) -> bool:
        return self.gone

    def _telemetry_usage(self, usage: Mapping[str, object]) -> None:
        self.usages.append(usage)


class Transport:
    """Only the remote I/O seam is fake; codecs and adapter run unchanged."""
    def __init__(self, sink: Sink) -> None:
        self.sink: Sink = sink
        self.responses: list[list[bytes]] = [response({"reasoning": "Now"}), response({"content": "Ответ"}, "stop", 7)]
        self.opens: int = 0
        self.closes: int = 0
        self.leases: int = 0
        self.after_first: list[bytes] = []
        self.disconnect_after: bool = False

    @contextmanager
    def lease(self) -> Generator[None]:
        assert self.leases == 0
        self.leases += 1
        try:
            yield
        finally:
            self.leases -= 1

    @contextmanager
    def open(self, path: str, payload: bytes, *, request_id: str, session_id: str) -> Generator[list[bytes]]:
        assert self.leases == 1 and self.opens == self.closes
        assert path.endswith("chat/completions") and request_id == "req-1" and session_id
        assert json.loads(payload)["stream"] is True
        chunks = self.responses[min(self.opens, len(self.responses) - 1)]
        self.opens += 1
        try:
            yield chunks
        finally:
            self.closes += 1
            if self.disconnect_after:
                self.sink.gone = True

    def chunks(self, resp: list[bytes]) -> Iterator[bytes]:
        for idx, chunk in enumerate(resp):
            yield chunk
            if idx == 0:
                self.after_first.append(bytes(self.sink.body))


@pytest.fixture(params=[GigaChatGoProAdapter, GigaChatGoProOpenAIAdapter])
def rig(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[GigaChatGoProAdapter, Transport, Sink]]:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setattr(gopro_shared, "_SLOTS", {})
    monkeypatch.setattr(runtime_env, "_SOURCES", {})
    monkeypatch.setattr(runtime_env, "_SNAPSHOTS", {})
    cls = cast("type[GigaChatGoProAdapter]", request.param)
    adapter = cls("gigachat-corp", {"base_url": "https://gigachat.sberdevices.ru"},
                  lambda: {"models": {"m": {"backend": "gigachat-corp", "upstream_model": "up"}}})
    sink = Sink()
    transport = Transport(sink)
    monkeypatch.setattr(adapter, "_get_transport", lambda: cast("GoProTransport", cast("object", transport)))
    monkeypatch.setattr(adapter, "_quota_lease", transport.lease)
    yield adapter, transport, sink
    assert transport.opens == transport.closes and transport.leases == 0


def handle(rig: tuple[GigaChatGoProAdapter, Transport, Sink], stream: bool = True, max_tokens: int = 65536) -> Sink:
    adapter, _, sink = rig
    adapter.handle(request={"model": "m", "messages": [{"role": "user", "content": "hi"}],
                            "stream": stream, "max_tokens": max_tokens, "stream_options": {"include_usage": True}},
                   headers={"X-Request-ID": "req-1"}, sink=sink)
    return sink


@pytest.mark.parametrize("stream", [True, False])
def test_incident_retries_without_leaking(rig: tuple[GigaChatGoProAdapter, Transport, Sink], stream: bool) -> None:
    """AC2: discard Now and its usage, deliver only the second response."""
    sink = handle(rig, stream)
    assert sink.starts == [200] and b"Now" not in sink.body
    assert "Ответ" in sink.body.decode() and b'"completion_tokens": 7' in sink.body
    assert rig[1].opens == 2 and rig[1].after_first[0] == b""
    assert len(sink.usages) == 1 and sink.usages[0]["completion_tokens"] == 7


@pytest.mark.parametrize("enabled", [None, "false"])
def test_flag_off(rig: tuple[GigaChatGoProAdapter, Transport, Sink], monkeypatch: pytest.MonkeyPatch, enabled: str | None) -> None:
    """AC1: default and explicit OFF preserve first-chunk delivery."""
    monkeypatch.delenv(FLAG) if enabled is None else monkeypatch.setenv(FLAG, enabled)
    sink = handle(rig)
    assert sink.starts == [200] and b"Now" in sink.body and rig[1].opens == 1
    assert b"Now" in rig[1].after_first[0]


@pytest.mark.parametrize("presend", [True, False])
@pytest.mark.parametrize("stream", [True, False])
def test_exhaustion(rig: tuple[GigaChatGoProAdapter, Transport, Sink], presend: bool, stream: bool) -> None:
    """AC3: exhausted retries never start HTTP 200; mapping remains failoverable."""
    _, transport, sink = rig
    transport.responses = transport.responses[:1]
    sink.accepts_presend_errors = presend
    if presend:
        with pytest.raises(PassthroughRouteRefusal) as caught:
            _ = handle(rig, stream)
        assert caught.value.status_code == 502 and b"upstream_premature_length" in caught.value.response_body
        assert sink.starts == []
    else:
        _ = handle(rig, stream)
        assert sink.starts == [502] and b"upstream_premature_length" in sink.body
    assert transport.opens == 3 and b"Now" not in sink.body and sink.usages == []


@pytest.mark.parametrize("delta,finish,tokens,max_tokens,immediate", [
    ({"reasoning": "Now"}, "length", 1, 8, True),
    ({"reasoning": "Now"}, "length", 1, 16, True),
    ({"reasoning": "x" * 65}, "length", 1, 65536, True),
    ({"content": "x"}, "length", 1, 65536, True),
    ({"tool_calls": [{"index": 0, "id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}]}, "length", 1, 65536, True),
    ({"reasoning": "Now"}, "stop", 1, 65536, False),
    ({"reasoning": "Now"}, "length", 25, 65536, False),
    ({"reasoning": "Now"}, "length", 17, 65536, False),
])
def test_no_false_positives(rig: tuple[GigaChatGoProAdapter, Transport, Sink], delta: Mapping[str, object], finish: str, tokens: int, max_tokens: int, immediate: bool) -> None:
    """AC4: legitimate length and normal finishes keep one attempt and exact timing."""
    rig[1].responses = [response(delta, finish, tokens)]
    sink = handle(rig, max_tokens=max_tokens)
    assert sink.starts == [200] and rig[1].opens == 1
    assert bool(rig[1].after_first[0]) is immediate
    assert (f'"finish_reason": "{finish}"').encode() in sink.body


@pytest.mark.parametrize("before", [True, False])
def test_disconnect(rig: tuple[GigaChatGoProAdapter, Transport, Sink], before: bool) -> None:
    """AC4/O-EXIT: cancellation before open or between attempts releases resources."""
    rig[2].gone = before
    rig[1].disconnect_after = not before
    _ = handle(rig)
    assert rig[1].opens == (0 if before else 1)
    assert rig[2].starts == [] and rig[2].body == b"" and rig[2].usages == []


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("width", [0, 1, 7, -1])
def test_chunk_invariance(rig: tuple[GigaChatGoProAdapter, Transport, Sink], width: int, stream: bool) -> None:
    """AC5/F-FSM-I2: whole, byte, seven-byte and seeded splits include UTF-8/escapes."""
    rig[1].responses[1] = response({"content": 'Ответ🙂\u2028\\"\n'}, "stop", 7)
    baseline = bytes(handle(rig, stream).body)
    rig[1].opens = rig[1].closes = 0
    rig[2].body.clear()
    rig[2].starts.clear()
    rig[2].usages.clear()
    rng = random.Random(42)
    for idx, frames in enumerate(rig[1].responses):
        wire = b"".join(frames)
        pieces: list[bytes] = []
        while wire:
            size = len(wire) if width == 0 else width if width > 0 else rng.randint(1, 19)
            pieces.append(wire[:size])
            wire = wire[size:]
        rig[1].responses[idx] = pieces
    sink = handle(rig, stream)
    assert bytes(sink.body) == baseline and rig[1].opens == 2


@pytest.mark.parametrize("key", ["premature_length_buffer_max_chars", "premature_length_max_completion_tokens", "premature_length_max_retries"])
@pytest.mark.parametrize("bad", [None, 0, -1, True, False])
def test_limits_fail_closed(key: str, bad: object) -> None:
    """AC6: missing/nonpositive/bool values cannot silently disable the guard."""
    settings = cast("dict[str, object]", json.loads((ROOT / "adapters/gigachat_gopro_defaults.json").read_text()))
    settings["safety_cap_s"] = 1800
    if bad is None:
        _ = settings.pop(key, None)
    else:
        settings[key] = bad
    with pytest.raises(ValueError, match=key):
        _ = load_gopro_limits(settings)


def test_restartless_kill_switch(rig: tuple[GigaChatGoProAdapter, Transport, Sink], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """AC7: dynamic config overrides env on the same adapter after snapshot refresh."""
    path = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    monkeypatch.setattr(runtime_env, "_SNAP_TTL_S", 0.0)
    _ = path.write_text(json.dumps({FLAG: True}))
    _ = handle(rig)
    assert rig[1].opens == 2
    _ = path.write_text(json.dumps({FLAG: False}))
    rig[1].responses = [response({"reasoning": "Now"})]
    rig[2].body.clear()
    rig[2].starts.clear()
    _ = handle(rig)
    assert rig[1].opens == 3 and b"Now" in rig[2].body


@pytest.mark.parametrize("tokens", [None, True, "25", 1, 16, 17])
@pytest.mark.parametrize("chars", [64, 65])
def test_guard_boundaries(tokens: object, chars: int) -> None:
    """AC4: exact thresholds and unknown/bool usage; no mutation of prior state."""
    guard = PrematureLengthGuard(True, 64, 16, 17)
    first = frame({"choices": [{"delta": {"reasoning": "я" * chars}}]}).decode()
    finish = frame({"choices": [{"finish_reason": "length"}]}).decode()
    state, output = guard.feed([first, finish, "data: [DONE]\n\n"])
    usage = {"completion_tokens": tokens} if tokens is not None else None
    remaining, triggered = state.finalize(usage)
    assert triggered is (chars == 64 and tokens != 17)
    assert output + remaining == ([] if triggered else [first, finish, "data: [DONE]\n\n"])
    assert guard.pending == () and guard.reasoning_chars == 0 and not guard.committed


def test_error_flushes_and_mapping_scrubs() -> None:
    """AC4: terminal error commits the whole prefix in order; details are sanitized."""
    prefix = frame({"choices": [{"delta": {"reasoning_content": "Now"}}]}).decode()
    error = frame({"error": {"message": "broken"}}).decode() + "data: [DONE]\n\n"
    guard, out = PrematureLengthGuard(True, 64, 16, 65536).feed([prefix])
    assert out == []
    guard, out = guard.feed([error])
    assert out == [prefix, error] and guard.committed and guard.finalize(None) == ([], False)
    mapping = upstream_premature_length("Bearer secret private", extra_secrets=("private",))
    assert mapping.retryable and mapping.failover and mapping.status_code == 502
    assert "secret" not in mapping.message and "private" not in mapping.message


def test_orchestrator_checks_cancel_before_each_attempt() -> None:
    """AC4: a disconnect after retry notification prevents invoking another attempt."""
    checks = iter([False, False, True])
    attempts: list[str] = []
    warnings: list[tuple[int, int]] = []
    def attempt() -> bool:
        attempts.append("discarded")
        return True
    run_guarded_exchange(attempt, 2, lambda: next(checks, True), lambda a, r: warnings.append((a, r)))
    assert attempts == ["discarded"] and warnings == [(1, 2)]


def test_reasoning_accumulates_across_frames() -> None:
    """AC4: cumulative reasoning commits at threshold+1 and preserves frame order."""
    guard = PrematureLengthGuard(True, 64, 16, 65536)
    prefix = frame({"choices": [{"delta": {"reasoning_content": "я" * 32}}]}).decode()
    guard, output = guard.feed([prefix, prefix])
    assert output == [] and guard.reasoning_chars == 64 and not guard.committed
    last = frame({"choices": [{"delta": {"reasoning": "я"}}]}).decode()
    guard, output = guard.feed([last])
    assert output == [prefix, prefix, last] and guard.committed
    finish = frame({"choices": [{"finish_reason": "length"}]}).decode()
    guard, output = guard.feed([finish])
    assert output == [finish] and guard.finalize({"completion_tokens": 1}) == ([], False)
