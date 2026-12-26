"""Red/green contracts for Cloudflare 1010 WAF 403 classification and opencode-go manifest paths."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from core import passthrough_pool_lease as pool
from core.passthrough_adapter_runtime import (
    PassthroughRequest,
    PassthroughRouteRefusal,
    RuntimeOptions,
    _RequestRuntime,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
OPENCODE_GO_PROVIDERS = (
    "opencode-go",
    "opencode-go-claude",
    "opencode-go-step",
    "opencode-go-sub1",
    "opencode-go-sub2",
    "opencode-go-subq",
    "opencode-go-breakglass",
)
OPENCODE_GO_API_KEY_PROVIDERS = (
    "opencode-go",
    "opencode-go-claude",
    "opencode-go-step",
    "opencode-go-subq",
    "opencode-go-breakglass",
)


def _lease() -> pool.AttemptPoolLease:
    return pool.AttemptPoolLease(SimpleNamespace(config={}), None)


@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        ("text/plain", b"error code: 1010", (False, "TRANSIENT", "http_403_waf")),
        ("text/plain; charset=utf-8", b"Error Code: 1010", (False, "TRANSIENT", "http_403_waf")),
        ("text/html", b"<html><body>Just a moment...</body></html>", (False, "TRANSIENT", "http_403_waf")),
        ("text/html; charset=utf-8", b"<!DOCTYPE html><html>cf-ray: 123</html>", (False, "TRANSIENT", "http_403_waf")),
        ("text/plain", b"Access denied by edge WAF", (False, "TRANSIENT", "http_403_waf")),
        ("application/json", b'{"error":{"type":"permission_error"}}', (False, "ACCOUNT", "http_403")),
        ("text/plain", b'{"error":"forbidden"}', (False, "ACCOUNT", "http_403")),
        (None, b'{"error":{"message":"workspace access denied"}}', (False, "ACCOUNT", "http_403")),
        (None, None, (False, "ACCOUNT", "http_403")),
        ("text/plain", b"", (False, "ACCOUNT", "http_403")),
    ],
)
def test_attempt_pool_lease_403_classification(
    content_type: str | None,
    body: bytes | None,
    expected: tuple[bool, str, str],
) -> None:
    lease = _lease()
    lease.record_status(403, content_type=content_type, body=body)
    assert lease._outcome() == expected


def test_attempt_pool_lease_record_status_backward_compatible() -> None:
    lease = _lease()
    lease.record_status(403)
    assert lease._outcome() == (False, "ACCOUNT", "http_403")


def test_record_exception_classifies_route_refusal_waf_and_json() -> None:
    waf_lease = _lease()
    waf_exc = PassthroughRouteRefusal(403, (("Content-Type", "text/plain"),), b"error code: 1010")
    pool._record_exception(waf_lease, waf_exc)
    assert waf_lease._outcome() == (False, "TRANSIENT", "http_403_waf")

    json_lease = _lease()
    json_exc = PassthroughRouteRefusal(
        403,
        (("Content-Type", "application/json"),),
        b'{"error":{"type":"permission_error"}}',
    )
    pool._record_exception(json_lease, json_exc)
    assert json_lease._outcome() == (False, "ACCOUNT", "http_403")


def test_request_runtime_exposes_non_2xx_body_to_tracked_runtime() -> None:
    body_bytes = b"error code: 1010" + b"x" * 5000
    emitted: list[bytes] = []

    class _Resp:
        status = 403

        def getheader(self, name: str, default: str | None = None) -> str | None:
            if name.lower() == "content-type":
                return "text/plain"
            return default

        def close(self) -> None:
            return None

    class _Sink:
        accepts_presend_errors = False
        scope = None

        def client_gone(self) -> bool:
            return False

    limits = SimpleNamespace(
        poll_interval_s=0.05,
        reader_join_timeout_s=0.1,
        read_timeout_s=1.0,
        nonstream_timeout_s=5.0,
        stream_timeout_s=5.0,
        open_timeout_s=5.0,
        idle_timeout_s=5.0,
        safety_cap_s=10.0,
    )
    adapter: Any = SimpleNamespace(
        id="opencode-go",
        _port=10830,
        _host="127.0.0.1",
        base_url="http://127.0.0.1:10830/go/v1",
        config={"id": "opencode-go", "base_url": "http://127.0.0.1:10830/go/v1"},
        limits=limits,
        _with_body_defaults=lambda raw: raw,
        _upstream_headers=lambda raw, hdrs, affinity_out=None: {},
        _read_presend_body=lambda resp: body_bytes,
        _response_headers=lambda resp: [("Content-Type", "text/plain")],
        _emit_response=lambda resp, sink, payload: emitted.append(payload[0]) or True,
    )
    req = PassthroughRequest(
        path="/chat/completions",
        raw_body=b'{"model":"deepseek-v4.1-flash"}',
        request={"model": "deepseek-v4.1-flash"},
        headers={},
        sink=_Sink(),
    )
    runtime = _RequestRuntime(
        adapter,
        req,
        RuntimeOptions(deadlines_fn=lambda _lim, _internal: (time.monotonic() + 10.0, time.monotonic() + 10.0)),
    )
    runtime.response = cast(Any, _Resp())
    lease = _lease()
    tracked = pool._TrackedRuntime(runtime, lease)
    runtime.respond()
    assert len(emitted) == 1
    assert getattr(runtime, "error_content_type", None) == "text/plain"
    assert len(getattr(runtime, "error_body", b"")) <= 4096
    tracked.close()
    assert lease._outcome() == (False, "TRANSIENT", "http_403_waf")


def test_opencode_go_manifests_and_fleet_json_paths() -> None:
    fleet = json.loads((REPO_ROOT / "fleet.json").read_text(encoding="utf-8"))
    backends = fleet["backends"]
    for provider_id in OPENCODE_GO_PROVIDERS:
        manifest_path = REPO_ROOT / "providers.d" / f"{provider_id}.yaml"
        raw_text = manifest_path.read_text(encoding="utf-8")
        assert "provider.opencode-go.options.headers" not in raw_text, provider_id
        data = yaml.safe_load(raw_text)
        http_cfg = data["transport"]["direct"]["http"]
        assert http_cfg["headers_from_json"]["key"] == "providers.opencode-go.headers", provider_id
        if provider_id in OPENCODE_GO_API_KEY_PROVIDERS:
            assert (
                http_cfg["api_key_ref"]["file_from_json"]["key"]
                == "providers.opencode-go.settings.apiKey"
            ), provider_id
        assert backends[provider_id]["headers_from_json"]["json_path"] == [
            "providers",
            "opencode-go",
            "headers",
        ], provider_id
