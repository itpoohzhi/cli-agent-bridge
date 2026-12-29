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
from core import waf_403_classifier as clf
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
    "opencode-go-hy",
    "opencode-go-step",
    "opencode-go-sub1",
    "opencode-go-sub2",
    "opencode-go-subq",
    "opencode-go-breakglass",
)
OPENCODE_GO_API_KEY_PROVIDERS = (
    "opencode-go",
    "opencode-go-claude",
    "opencode-go-hy",
    "opencode-go-step",
    "opencode-go-subq",
    "opencode-go-breakglass",
)


class _StubResp:
    status = 403

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return "text/plain" if name.lower() == "content-type" else default

    def close(self) -> None:
        return None


class _StubSink:
    accepts_presend_errors = False
    scope = None

    def client_gone(self) -> bool:
        return False


def _lease() -> pool.AttemptPoolLease:
    return pool.AttemptPoolLease(SimpleNamespace(config={}), None)


def _stub_adapter(body_bytes: bytes, emitted: list[bytes]) -> Any:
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
    return SimpleNamespace(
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


@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        ("text/plain", b"error code: 1010", (False, "TRANSIENT", "http_403_waf")),
        ("text/plain; charset=utf-8", b"Error Code: 1010", (False, "TRANSIENT", "http_403_waf")),
        ("text/plain; charset=utf-8", b"Edge access denied", (False, "TRANSIENT", "http_403_waf")),
        ("text/html", b"<html><body>Just a moment...</body></html>", (False, "TRANSIENT", "http_403_waf")),
        ("text/html; charset=utf-8", b"<!DOCTYPE html><html>cf-ray: 123</html>", (False, "TRANSIENT", "http_403_waf")),
        ("text/plain", b"Access denied by edge WAF", (False, "TRANSIENT", "http_403_waf")),
        ("application/octet-stream", b"error code: 1010", (False, "TRANSIENT", "http_403_waf")),
        ("application/json", b'{"error":{"type":"permission_error"}}', (False, "ACCOUNT", "http_403")),
        ("text/plain", b'{"error":"forbidden"}', (False, "ACCOUNT", "http_403")),
        (None, b'{"error":{"message":"workspace access denied"}}', (False, "ACCOUNT", "http_403")),
        ("application/xml", b"<error>Forbidden</error>", (False, "ACCOUNT", "http_403")),
        (None, b"Forbidden", (False, "ACCOUNT", "http_403")),
        ("text/plain", b"   ", (False, "ACCOUNT", "http_403")),
        (None, None, (False, "ACCOUNT", "http_403")),
        ("text/plain", b"", (False, "ACCOUNT", "http_403")),
    ],
)
def test_attempt_pool_lease_403_classification(
    content_type: str | None,
    body: bytes | None,
    expected: tuple[bool, str, str],
) -> None:
    assert clf.classify_http_403(content_type, body) == expected
    lease = _lease()
    lease.record_status(403, content_type=content_type, body=body)
    assert lease._outcome() == expected


def test_attempt_pool_lease_record_status_backward_compatible() -> None:
    lease = _lease()
    lease.record_status(403)
    assert lease._outcome() == (False, "ACCOUNT", "http_403")


def test_header_value_handles_mapping_sequences_and_invalid_inputs() -> None:
    mapping = {"X-Other": "ignore", "Content-Type": "text/plain", "Retry-After": "12"}
    assert clf._header_value(mapping, "content-type") == "text/plain"
    assert clf._header_value(mapping, "retry-after") == "12"
    assert clf._header_value(mapping, "missing") is None
    seq = ["bad", ("only_one",), ("a", "b", "c"), ("X-Other", "val"), ("Retry-After", "42")]
    assert clf._header_value(seq, "retry-after") == "42"
    assert clf._header_value(seq, "content-type") is None
    for invalid in (None, 123, "Retry-After: 5", b"Retry-After: 5"):
        assert clf._header_value(invalid, "retry-after") is None


def test_extract_runtime_http_meta_edge_cases() -> None:
    assert clf.extract_runtime_http_meta(SimpleNamespace(response=None)) == (None, None, None, None)
    bad_status = SimpleNamespace(
        response=SimpleNamespace(status="403", getheader=lambda _k: "5"),
        error_content_type="text/plain",
        error_body=b"x",
    )
    assert clf.extract_runtime_http_meta(bad_status) == (None, None, None, None)
    headers = {"Content-Type": "text/html", "Retry-After": "9"}
    fallback_rt = SimpleNamespace(
        response=SimpleNamespace(status=403, getheader=headers.get),
        error_content_type=None,
        error_body=bytearray(b"<html>"),
    )
    assert clf.extract_runtime_http_meta(fallback_rt) == (403, "9", "text/html", b"<html>")
    explicit_rt = SimpleNamespace(
        response=SimpleNamespace(status=403, getheader=lambda _k: "text/plain"),
        error_content_type="application/json",
        error_body=None,
    )
    assert clf.extract_runtime_http_meta(explicit_rt) == (403, "text/plain", "application/json", None)
    no_getter_rt = SimpleNamespace(response=SimpleNamespace(status=403), error_content_type=None)
    assert clf.extract_runtime_http_meta(no_getter_rt) == (403, None, None, None)


def test_extract_exception_http_meta_status_headers_and_body() -> None:
    assert clf.extract_exception_http_meta(RuntimeError("plain")) == (None, None, None, None)
    non_int = RuntimeError("bad")
    setattr(non_int, "status", "403")
    setattr(non_int, "headers", {"Retry-After": "3"})
    setattr(non_int, "body", b"x")
    assert clf.extract_exception_http_meta(non_int) == (None, None, None, None)
    alt = RuntimeError("alt")
    setattr(alt, "status_code", 403)
    setattr(alt, "response_headers", {"Content-Type": "text/plain", "Retry-After": "7"})
    setattr(alt, "response_body", b"error code: 1010")
    assert clf.extract_exception_http_meta(alt) == (403, "7", "text/plain", b"error code: 1010")
    direct = PassthroughRouteRefusal(403, (("X-Other", "1"), ("Retry-After", "5"), ("Content-Type", "text/html")), b"<html>")
    assert clf.extract_exception_http_meta(direct) == (403, "5", "text/html", b"<html>")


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
    req = PassthroughRequest(
        path="/chat/completions",
        raw_body=b'{"model":"deepseek-v4.1-flash"}',
        request={"model": "deepseek-v4.1-flash"},
        headers={},
        sink=_StubSink(),
    )
    opts = RuntimeOptions(
        deadlines_fn=lambda _lim, _internal: (time.monotonic() + 10.0, time.monotonic() + 10.0)
    )
    runtime = _RequestRuntime(_stub_adapter(body_bytes, emitted), req, opts)
    runtime.response = cast(Any, _StubResp())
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
