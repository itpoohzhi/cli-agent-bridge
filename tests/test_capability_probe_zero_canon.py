from __future__ import annotations

# Focused Zero-Canon header checks for capability_probe.py tool vs plain probes.
import functools
from typing import Any

from tests.test_capability_probe import FakeBridge, KEY, cp


def _make_zc_probe_ctx(hub_url: str) -> Any:
    settings = cp.ProbeSettings.from_env({})
    return cp.ProbeContext(
        model_id="probe-model",
        chat_url=hub_url + "/chat/completions",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + KEY,
            "X-Review-Profile": "Zero-Canon",
        },
        http=functools.partial(
            cp.urllib_transport,
            max_bytes=settings.max_bytes,
            safety_cap_s=settings.safety_cap_s,
        ),
        settings=settings,
        api_key=KEY,
    )


def _assert_non_tool_headers(requests: list[dict[str, Any]]) -> None:
    plain = [
        req for req in requests
        if not req["payload"].get("tools")
        and "reasoning_effort" not in req["payload"]
    ]
    p1 = next(r for r in plain if not r["payload"].get("stream"))
    p2 = next(r for r in plain if r["payload"].get("stream"))
    p4 = next(r for r in requests if "reasoning_effort" in r["payload"])
    assert p1["headers"]["X-Review-Profile"] == "Zero-Canon"
    assert p2["headers"]["X-Review-Profile"] == "Zero-Canon"
    assert p4["headers"]["X-Review-Profile"] == "Zero-Canon"


def _assert_tool_headers(requests: list[dict[str, Any]]) -> None:
    tools_reqs = [r for r in requests if r["payload"].get("tools")]
    assert len(tools_reqs) >= 3
    for req in tools_reqs:
        lower_headers = {k.lower() for k in req["headers"]}
        assert "x-review-profile" not in lower_headers


def test_probe_zero_canon_headers_only_for_non_tool_checks() -> None:
    bridge = FakeBridge()
    try:
        ctx = _make_zc_probe_ctx(bridge.hub_url)
        assert cp.check_p1(ctx).result == cp.PASS
        assert cp.check_p2(ctx).result == cp.PASS
        assert cp.check_p3(ctx).result == cp.PASS
        assert "low" in cp.check_p4(ctx, ("low",))["proven"]
        assert cp.check_p5(ctx).result == cp.PASS
        _assert_non_tool_headers(bridge.requests)
        _assert_tool_headers(bridge.requests)
        assert ctx.headers["X-Review-Profile"] == "Zero-Canon"
    finally:
        bridge.close()
