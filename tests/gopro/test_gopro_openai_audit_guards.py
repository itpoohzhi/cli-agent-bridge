"""Регрессии canonical OpenAI: общая квота, usage, текстовый контракт."""
from __future__ import annotations

# Проверки общей квоты и telemetry hook требуют доступа к внутреннему шву.
# pyright: reportPrivateUsage=false

import json
from collections.abc import Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from typing import cast

import pytest

from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from adapters.gigachat_gopro_openai_adapter import GigaChatGoProOpenAIAdapter
from core.backend_adapter import PreSendTransientError
from core.defaults import BRIDGE_TELEMETRY_BACKEND_TOPOLOGY
from core.gopro_codec_history import GoProRequestError
from core.gopro_limits import GoProLimits
from core.gopro_shared import report_sink_usage, reset_shared_registries, shared_slots
from core.gopro_sse import GoProStreamTranscoder
from tests.gopro.fake_upstream import FakeUpstream
from tests.gopro.test_gopro_openai_adapter import ROOT, build, limits, mapping
from tests.gopro.test_gopro_openai_exchange import (
    BACKEND, HOST, MODEL, Exchange, catalog, exchange, frames, handle,
)

__all__ = ["exchange", "limits"]
USAGE: dict[str, object] = {
    "prompt_tokens": 11, "completion_tokens": 7,
    "prompt_tokens_details": {"cached_tokens": 5},
    "completion_tokens_details": {"reasoning_tokens": 3},
}


@pytest.fixture(autouse=True)
def isolated_registries() -> Iterator[None]:
    reset_shared_registries()
    yield
    reset_shared_registries()


def wire(payload: dict[str, object]) -> bytes:
    return FakeUpstream.frame("message", payload)


def split_tail(*, done: bool = True, usage: bool = True) -> bytes:
    data = wire({"choices": [{"delta": {"content": "ok"}}]})
    data += wire({"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": None})
    if usage:
        data += wire({"choices": [], "usage": USAGE})
    return data + (b"data: [DONE]\n\n" if done else b"")


@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize("include", [False, True])
@pytest.mark.parametrize("includes_cache,prompt", [(False, 16), (True, 11)])
def test_split_usage_tail(done: bool, include: bool, includes_cache: bool, prompt: int) -> None:
    codec = GoProStreamTranscoder(MODEL, include_usage=include, input_includes_cache=includes_cache)
    output: list[str] = []
    for byte in split_tail(done=done):
        output.extend(codec.feed(bytes([byte])))
    output.extend(codec.close())
    text = "".join(output)
    assert text.count("data: [DONE]") == 1 and '"error"' not in text
    assert ('"usage":' in text) is include
    expected = {"prompt_tokens": prompt, "completion_tokens": 7, "total_tokens": prompt + 7,
                "prompt_tokens_details": {"cached_tokens": 5},
                "completion_tokens_details": {"reasoning_tokens": 3}}
    assert codec.usage == expected
    snapshot = codec.usage
    assert snapshot is not None
    snapshot["prompt_tokens"] = -1
    assert codec.usage == expected


def test_clean_eof_after_finish_without_usage() -> None:
    codec = GoProStreamTranscoder(MODEL, include_usage=True)
    text = "".join(codec.feed(split_tail(done=False, usage=False)) + codec.close())
    assert text.count("data: [DONE]") == 1 and '"error"' not in text
    assert codec.usage is None and '"usage":' not in text


class Telemetry:
    def __init__(self) -> None:
        self.observed: list[dict[str, object]] = []

    def _telemetry_usage(self, usage: dict[str, object]) -> None:
        self.observed.append(usage)


class TelemetrySink:
    accepts_presend_errors: bool = False

    def __init__(self) -> None:
        self._handler: Telemetry = Telemetry()
        self.body: bytearray = bytearray()
        self.status: int = 0

    def start(self, status: int, _headers: list[tuple[str, str]]) -> None:
        self.status = status

    def write(self, data: bytes) -> None:
        self.body.extend(data)

    def client_gone(self) -> bool:
        return False


@pytest.mark.parametrize("includes_cache,prompt", [(False, 16), (True, 11)])
@pytest.mark.parametrize("stream", [False, True])
def test_telemetry_independent_of_client_usage(exchange: Exchange, includes_cache: bool, prompt: int, stream: bool) -> None:
    exchange.adapter._gopro_config = dict(exchange.adapter._gopro_config) | {"input_includes_cache": includes_cache}
    exchange.upstream.faults.frames = (split_tail(),)
    sink = TelemetrySink()
    exchange.adapter.handle(request={"model": MODEL, "messages": [{"role": "user", "content": "q"}], "stream": stream},
                            headers={"X-Session-ID": "audit"}, sink=sink)
    assert sink.status == 200 and len(sink._handler.observed) == 1
    usage = sink._handler.observed[0]
    assert usage["prompt_tokens"] == prompt and usage["total_tokens"] == prompt + 7
    assert usage["completion_tokens_details"] == {"reasoning_tokens": 3}
    assert usage["prompt_tokens_details"] == {"cached_tokens": 5}
    if stream:
        assert b'"usage":' not in sink.body
    else:
        assert mapping(mapping(cast("object", json.loads(sink.body)))["usage"]) == usage


def test_report_sink_usage_without_handler() -> None:
    report_sink_usage(object(), USAGE)
    sink = TelemetrySink()
    report_sink_usage(sink, None)
    assert sink._handler.observed == []


def test_two_adapters_share_token_single_flight(exchange: Exchange) -> None:
    exchange.upstream.faults.frames = frames({"content": "ok"})
    other = GigaChatGoProOpenAIAdapter(BACKEND, {"base_url": HOST}, catalog)
    second = Exchange(other, exchange.upstream, exchange.limits)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_call = pool.submit(handle, exchange, stream=True)
        second_call = pool.submit(handle, second, stream=False)
        assert first_call.result().status == second_call.result().status == 200
    assert [r.path for r in exchange.upstream.requests].count(exchange.limits.token_path) == 1
    assert exchange.adapter._get_transport()._token_manager is other._get_transport()._token_manager


def test_shared_quota_blocks_third_exchange(exchange: Exchange) -> None:
    config: dict[str, object] = {
        "base_url": HOST, "idle_timeout_s": exchange.limits.safety_cap_s,
        "safety_cap_s": exchange.limits.safety_cap_s, "max_concurrent": 2,
        "quota_group": "audit-shared", "allow_base_url": [
            {"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443, "path_prefix": "/"}],
    }
    v2 = GigaChatGoProAdapter("audit-v2", config, catalog)
    openai = GigaChatGoProOpenAIAdapter("audit-openai", config, catalog)
    first, second = v2._get_transport(), openai._get_transport()
    assert first._slots is second._slots
    assert first._token_manager is second._token_manager
    assert v2._quota_group_name() == openai._quota_group_name() == "audit-shared"
    assert v2._quota_slots() == openai._quota_slots() == 2
    exchange.upstream.faults.frames = frames({"content": "ok"})
    with ExitStack() as stack:
        _ = stack.enter_context(first.open(exchange.limits.chat_path, b"{}"))
        _ = stack.enter_context(second.open(exchange.limits.openai_chat_path, b"{}"))
        with pytest.raises(PreSendTransientError):
            with second.open(exchange.limits.openai_chat_path, b"{}"):
                pytest.fail("third exchange admitted")
    assert [r.path for r in exchange.upstream.requests].count(exchange.limits.token_path) == 1
    assert first.active_count() == second.active_count() == 0
    assert second._slots.acquire(blocking=False)
    second._slots.release()


def test_minimum_cap_applies_to_existing_slots() -> None:
    slots = shared_slots("minimum", 3)
    assert slots.acquire(blocking=False) and slots.acquire(blocking=False)
    assert shared_slots("minimum", 1) is slots
    assert not slots.acquire(blocking=False)
    slots.release()
    assert not slots.acquire(blocking=False)
    slots.release()
    assert slots.acquire(blocking=False)
    slots.release()


@pytest.mark.parametrize("content", [[{"type": "image_url", "image_url": {"url": "secret"}}],
                                     [{"type": "input_audio"}], [{"type": "unknown"}],
                                     [{"type": "text", "text": 1}], [None], None, 1])
def test_non_text_rejected(limits: GoProLimits, content: object) -> None:
    with pytest.raises(GoProRequestError) as caught:
        _ = build(limits, {"messages": [{"role": "user", "content": content}]})
    assert caught.value.status == 400


@pytest.mark.parametrize("key", ["parallel_tool_calls", "profanity_check"])
@pytest.mark.parametrize("value", [False, True, 0, 1, "true", None, [], {}])
def test_strict_bool_options(limits: GoProLimits, key: str, value: object) -> None:
    if isinstance(value, bool):
        assert build(limits, {key: value})[key] is value
    else:
        with pytest.raises(GoProRequestError) as caught:
            _ = build(limits, {key: value})
        assert caught.value.status == 400


def test_tool_argument_continuation() -> None:
    codec = GoProStreamTranscoder(MODEL)
    first = {"index": 0, "id": "call", "function": {"name": "lookup", "arguments": "{"}}
    tail = {"index": 0, "id": "", "function": {"name": "", "arguments": "}"}}
    output = codec.feed(wire({"choices": [{"delta": {"tool_calls": [first]}}]}))
    output += codec.feed(wire({"choices": [{"delta": {"tool_calls": [tail]}}]}))
    chunks = [mapping(cast("object", json.loads(frame.removeprefix("data: ")))) for frame in output]
    choice = mapping(cast("list[object]", chunks[-1]["choices"])[0])
    delta = mapping(choice["delta"])
    assert delta["tool_calls"] == [{"index": 0, "function": {"arguments": "}"}}]
    assert '"id": "call"' in output[0] and '"name": "lookup"' in output[0]


def test_canonical_aliases_and_topology() -> None:
    fleet = mapping(cast("object", json.loads((ROOT / "fleet.json").read_text())))
    aliases = mapping(fleet["aliases"])
    assert MODEL + "-openai" not in aliases
    assert any(mapping(item).get("id") == MODEL + "-openai" for item in cast("list[object]", fleet["models"]))
    for suffix, effort in (("-off", "off"), ("-high", "high")):
        assert aliases[MODEL + "-openai" + suffix] == {"backend_id": MODEL, "backend": BACKEND, "effort": effort}
    assert "gigachat-corp-openai" not in mapping(fleet["backends"])
    assert BRIDGE_TELEMETRY_BACKEND_TOPOLOGY[BACKEND] == (HOST, "direct")


@pytest.mark.parametrize("fail", [False, True])
def test_exchange_holds_cross_process_lease(exchange: Exchange, monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    observed: list[str] = []

    @contextmanager
    def lease() -> Generator[None]:
        observed.append("enter")
        try:
            yield
        finally:
            observed.append("exit")

    monkeypatch.setattr(exchange.adapter, "_quota_lease", lease)
    exchange.upstream.faults.frames = frames({"content": "ok"}, "response_filter" if fail else "stop")
    sink = handle(exchange, stream=True)
    assert sink.status == 200 and observed == ["enter", "exit"]


def test_manifest_cap_can_be_tightened(exchange: Exchange) -> None:
    _ = exchange
    first = GigaChatGoProOpenAIAdapter(BACKEND, {"base_url": HOST, "max_concurrent": 2}, catalog)
    second = GigaChatGoProOpenAIAdapter(BACKEND, {"base_url": HOST, "max_concurrent": 1}, catalog)
    assert first._quota_slots() == 2 and second._quota_slots() == 1
    slots = first._get_transport()._slots
    assert second._get_transport()._slots is slots
    with slots:
        assert not slots.acquire(blocking=False)
